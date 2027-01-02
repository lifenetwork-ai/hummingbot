import type { components } from '../../core/api/schema'
import { formatUtcDateTime } from '../../shared/utils/dateTime'
import { formatPercentage, formatUsdt, formatWindowDuration } from '../../shared/utils/formatters'
import type { IncidentBundleBlocker } from '../../shared/utils/incidentBundle'
import type { OverviewModel } from './model'
import type {
  CapitalRiskView,
  LiquidityMarketView,
  LiquiditySideDiagnosis,
  MandateView,
} from './supplement'

export interface TriageReconciliationSummary {
  previousState?: string
  state: string | null
  finishedAt: string | null
  isOverdue: boolean
  overdueLabel: string | null
  reasons: string[]
}

export type TriageSeverity = 'normal' | 'watch' | 'action' | 'escalate'

export interface TriageFinding {
  severity: TriageSeverity
  what: string
  impact: string
  steps: string[]
  doNot: string[]
  blockers: IncidentBundleBlocker[]
  hasQuoteDeficit?: boolean
  allExpectedTwoSided?: boolean
  backendManagedRecovery?: boolean
  unverified?: boolean
}

const SEVERITY_RANK: Record<TriageSeverity, number> = {
  normal: 0,
  watch: 1,
  action: 2,
  escalate: 3,
}

function maxSeverity(a: TriageSeverity, b: TriageSeverity): TriageSeverity {
  return SEVERITY_RANK[b] > SEVERITY_RANK[a] ? b : a
}

function marketLabel(market: string): string {
  return market === 'spot' ? 'Spot' : market === 'perpetual' ? 'Perp' : market
}

function formatUtcTime(iso?: string | null): string | null {
  if (!iso) return null
  const parsed = Date.parse(iso)
  if (!Number.isFinite(parsed)) return iso
  return `${new Date(parsed).toISOString().slice(11, 19)} UTC`
}

const POLICY_GUARD_CODES = new Set([
  'spot_outflow_blocked',
  'spot_outflow_limit',
  'inventory_limit',
  'inventory_skew_buy_suppressed',
  'inventory_skew_buy_below_minimum',
  'inventory_skew_sell_suppressed',
  'inventory_skew_sell_below_minimum',
  'allocation_limit',
  'cooldown',
  'wallet_requote_wait',
])

function stageLabel(stage: LiquiditySideDiagnosis['stage']): string {
  switch (stage) {
    case 'cancel_confirmation':
      return 'awaiting cancel confirmation'
    case 'submission_pending':
      return 'awaiting order confirmation'
    case 'proposal_confirmation':
      return 'awaiting confirmation'
    case 'executor_report':
      return 'awaiting executor report'
    case 'executor_activity':
      return 'executor active'
    case 'cooldown':
      return 'in cooldown'
    case 'trading_conditions':
      return 'restricted by trading conditions'
    default:
      return 'reason unconfirmed'
  }
}

export interface MarketTriageClassification {
  market: string
  pair: string | null
  severity: TriageSeverity
  kind: 'two_sided' | 'one_sided' | 'no_quotes' | 'unverified'
  what: string | null
  impact: string | null
  steps: string[]
  doNot: string[]
  blockers: IncidentBundleBlocker[]
  hasQuoteDeficit: boolean
}

/** Pure per-market quote classification based on current observed evidence. */
export function classifyMarketQuote(
  market: LiquidityMarketView,
  fallbackObservedAt: string | null,
): MarketTriageClassification {
  const mLabel = marketLabel(market.market)
  const displayName = `${market.pair ?? mLabel} (${mLabel})`
  const observedAt = market.observedAt ?? fallbackObservedAt

  // 1. Unverified / stale / session mismatch / unknown counts
  if (
    market.observation === 'session_mismatch' ||
    market.observation === 'stale' ||
    market.observation === 'unknown' ||
    market.buyOrderCount === null ||
    market.sellOrderCount === null
  ) {
    const stateDesc =
      market.observation === 'session_mismatch'
        ? 'unverified (session/generation mismatch)'
        : market.observation === 'stale'
          ? 'STALE'
          : 'unverified'
    const timeText = formatUtcTime(observedAt)
    return {
      market: market.market,
      pair: market.pair,
      severity: 'watch',
      kind: 'unverified',
      what: `${displayName} quote state is ${stateDesc}${timeText ? ` (last liquidity observation ${timeText})` : ''}.`,
      impact: 'Live working order counts cannot be verified; do not assume quotes are healthy or zero.',
      steps: ['Refresh Overview and verify bot/owner connectivity before making session changes.'],
      doNot: [],
      blockers: [
        {
          label: `${mLabel} Unverified`,
          detail: `${displayName} (${market.observation ?? 'unknown_counts'})`,
        },
      ],
      hasQuoteDeficit: false,
    }
  }

  const buyCount = market.buyOrderCount
  const sellCount = market.sellOrderCount

  // 2. Both sides = 0 in a running session
  if (buyCount === 0 && sellCount === 0) {
    const warningActive = market.warningActive === true
    const noQuoteSeconds = market.why?.quotingAbsentSeconds ?? null
    const durationText =
      noQuoteSeconds !== null && Number.isFinite(noQuoteSeconds)
        ? ` · observed ${Math.round(noQuoteSeconds)}s`
        : ''
    const severity: TriageSeverity = warningActive ? 'action' : 'watch'
    const steps: string[] = []
    const diagnosisFromLiquidity = market.activitySource !== 'status'

    if (diagnosisFromLiquidity) {
      const buyAction = market.sides?.buy.diagnosis?.next_action
      const sellAction = market.sides?.sell.diagnosis?.next_action
      if (buyAction) steps.push(buyAction)
      if (sellAction && sellAction !== buyAction) steps.push(sellAction)
    }
    if (steps.length === 0) {
      steps.push('Inspect Quote details for both BUY and SELL reasons to see why no orders are active.')
    }

    return {
      market: market.market,
      pair: market.pair,
      severity,
      kind: 'no_quotes',
      what: `${displayName}: No active quotes (0 BUY / 0 SELL${durationText}).`,
      impact: 'No working orders are currently observed on either side in this running session (this does not mean the bot is stopped).',
      steps,
      doNot: [],
      blockers: [
        {
          label: `${mLabel} No Active Quotes`,
          detail: `${displayName} (0 BUY / 0 SELL${durationText})`,
          technicalCode: warningActive ? 'no_quotes_warning_active' : 'no_quotes',
        },
      ],
      hasQuoteDeficit: true,
    }
  }

  // 3. One side = 0, other side > 0
  if (buyCount === 0 || sellCount === 0) {
    const missingSide: 'buy' | 'sell' = buyCount === 0 ? 'buy' : 'sell'
    const missingSideLabel = missingSide === 'buy' ? 'BUY' : 'SELL'
    const activeSideLabel = missingSide === 'buy' ? 'SELL' : 'BUY'
    const sideEvidence = market.sides?.[missingSide]
    const diagnosis = sideEvidence?.diagnosis ?? null
    const diagnosisFromLiquidity = market.activitySource !== 'status'
    const warningAfterSeconds = market.warningAfterSeconds ?? null

    // Backend rule (mm_quote_activity.py): escalate only for waiting stages (excluding trading_conditions & cooldown)
    // when warning_after_seconds > 0 and observed_seconds >= warning_after_seconds.
    const isWaitingStage =
      diagnosis !== null &&
      diagnosis.stage !== 'trading_conditions' &&
      diagnosis.stage !== 'cooldown'
    const thresholdExceeded =
      diagnosisFromLiquidity &&
      isWaitingStage &&
      warningAfterSeconds !== null &&
      warningAfterSeconds > 0 &&
      diagnosis.observed_seconds >= warningAfterSeconds

    const severity: TriageSeverity = thresholdExceeded ? 'action' : 'watch'
    const whatParts: string[] = [
      `Observed quoting: ${market.pair ?? market.market} is ONE-SIDED (${activeSideLabel} only; ${buyCount} BUY / ${sellCount} SELL).`,
    ]

    if (diagnosis && diagnosisFromLiquidity) {
      whatParts.push(
        `${missingSideLabel} ${stageLabel(diagnosis.stage)} · observed ${Math.round(diagnosis.observed_seconds)}s.`,
      )
    } else if (diagnosis && !diagnosisFromLiquidity) {
      const statusTime = formatUtcTime(market.activityObservedAt)
      whatParts.push(
        `Last status diagnosis${statusTime ? ` (${statusTime})` : ''}: ${missingSideLabel} ${stageLabel(diagnosis.stage)}.`,
      )
    } else if (sideEvidence?.reasonCodes && sideEvidence.reasonCodes.length > 0) {
      whatParts.push(`${missingSideLabel} reason: ${sideEvidence.reasonCodes.join(', ')}.`)
    }

    const steps: string[] = []
    if (diagnosis?.next_action && diagnosisFromLiquidity) {
      steps.push(diagnosis.next_action)
    } else {
      steps.push(
        'Inspect Quote details and Capital Protection to check whether a policy guard, balance limit, or pending order refresh explains the empty side.',
      )
    }

    const isPolicyConstrained =
      diagnosis?.stage === 'trading_conditions' ||
      diagnosis?.stage === 'cooldown' ||
      Boolean(sideEvidence?.reasonCodes?.some((code) => POLICY_GUARD_CODES.has(code)))

    const doNot: string[] = isPolicyConstrained
      ? ['Do not reset protective state or raise configured limits to bypass policy restrictions.']
      : []

    return {
      market: market.market,
      pair: market.pair,
      severity,
      kind: 'one_sided',
      what: whatParts.join(' '),
      impact: 'An empty quote side prevents two-sided quoting in the current observation.',
      steps,
      doNot,
      blockers: [
        {
          label: `${mLabel} One-Sided (${activeSideLabel} only)`,
          detail: `${displayName} (${buyCount} BUY / ${sellCount} SELL)`,
          technicalCode: diagnosis?.stage ?? sideEvidence?.reasonCodes?.[0],
        },
      ],
      hasQuoteDeficit: true,
    }
  }

  // 4. Verified two-sided
  return {
    market: market.market,
    pair: market.pair,
    severity: 'normal',
    kind: 'two_sided',
    what: null,
    impact: null,
    steps: [],
    doNot: [],
    blockers: [],
    hasQuoteDeficit: false,
  }
}

interface RankedSection {
  severity: TriageSeverity
  steps: string[]
  doNot: string[]
}

export function deriveTriageFinding({
  statusData,
  model,
  mandate,
  liquidityMarkets,
  capital,
  reconciliation,
}: {
  statusData?: components['schemas']['StatusResponseOutput'] | null
  model: OverviewModel
  mandate: MandateView
  liquidityMarkets: LiquidityMarketView[]
  capital: CapitalRiskView
  reconciliation?: TriageReconciliationSummary | null
}): TriageFinding {
  let severity: TriageSeverity = 'normal'
  const whatParts: string[] = []
  const impactParts: string[] = []
  const rankedSections: RankedSection[] = []
  const blockers: IncidentBundleBlocker[] = []

  let hasQuoteDeficit = false
  let allExpectedTwoSided = false
  let backendManagedRecovery = false
  let unverified = false

  const addSection = (secSeverity: TriageSeverity, secSteps: string[], secDoNot: string[] = []) => {
    severity = maxSeverity(severity, secSeverity)
    rankedSections.push({ severity: secSeverity, steps: secSteps, doNot: secDoNot })
  }

  const recovery = statusData?.recovery
  const drawdown = model.risk.drawdown ?? statusData?.drawdown
  const outflow = model.risk.spotOutflow ?? statusData?.spot_outflow
  const statusFresh = model.observation.status === 'fresh'

  const outflowBlocked = Boolean(
    statusFresh && outflow?.ready && !outflow.stale && outflow.buy_allowed === false,
  )
  const drawdownBlocked = Boolean(
    statusFresh &&
      drawdown?.operator_action_required &&
      !drawdown.stale &&
      (drawdown.reason_code === 'drawdown_global_limit' ||
        drawdown.reason_code === 'drawdown_controller_limit'),
  )
  const lowSlaMarkets = liquidityMarkets.filter(
    (m) =>
      m.coverageFraction !== null &&
      m.coverageTargetFraction !== null &&
      m.coverageFraction < m.coverageTargetFraction - 0.05,
  )
  const quoteGuardsActive = (statusData?.markets ?? []).filter(
    (m) => m.quote_guard && (!m.quote_guard.ready || Boolean(m.quote_guard.reason_code)),
  )
  const stalePositions = capital.positions.filter((p) => p.stale)
  const staleBalances = model.accounts
    .flatMap((a) => a.balances)
    .filter((b) => b.observation === 'stale' || b.stale || b.present_in_latest_snapshot === false)

  const operator = statusFresh ? model.task?.operator ?? statusData?.operator : null
  const phase = model.task?.runtime?.phase
  const waitingForMarket = phase === 'waiting_for_mm_readiness' || phase === 'reconciling_orders'
  const needsSupport = operator?.next_action === 'contact_support'
  const autoRecovery = recovery?.halted && recovery.next_action === 'wait'
  if (needsSupport || operator?.state === 'needs_attention') {
    backendManagedRecovery = Boolean(recovery?.halted)
    whatParts.push(operator.label)
    impactParts.push(operator.detail)
    addSection('escalate', [needsSupport ? 'Contact support. ' + operator.detail : operator.detail])
    blockers.push({ label: operator.label, detail: operator.detail })
  } else if (
    autoRecovery ||
    (statusFresh && !recovery?.halted &&
      (waitingForMarket || operator?.state === 'waiting' || operator?.next_action === 'wait'))
  ) {
    backendManagedRecovery = Boolean(autoRecovery)
    const label = operator?.label ?? (autoRecovery ? 'Recovery in progress' : 'Waiting for trading readiness')
    const detail = operator?.detail ?? (autoRecovery ? recovery.detail : null) ?? 'Wait for the service to complete its checks.'
    whatParts.push(label)
    impactParts.push(detail)
    addSection('watch', [detail])
    blockers.push({ label, detail })
  } else if (recovery?.halted || mandate.operationalStatus === 'HALTED') {
    backendManagedRecovery = true
    const recoveryReason = recovery?.cause?.current_reason_code ?? null
    whatParts.push(
      `Trading is halted for safety recovery (${recoveryReason ?? 'recovery lock active'}).`,
    )
    impactParts.push('No new quotes are placed until the recovery lock is reviewed and cleared.')
    addSection(
      'escalate',
      [
        'Open Administration → Incident Recovery to inspect blockers before starting any new session.',
        'Copy an Incident Bundle and share it with Engineering if the root cause is unclear.',
      ],
      ['Do not bypass or reset recovery state without verifying open orders and venue balances first.'],
    )
    blockers.push({
      label: 'Recovery Halt',
      detail: recovery?.detail ?? 'Trading halted pending recovery verification',
      technicalCode: recoveryReason ?? undefined,
    })
  }

  // 2. Drawdown breach (Escalate immediately)
  if (drawdownBlocked) {
    const detail = drawdown?.reason_code === 'drawdown_controller_limit'
      ? `Controller ${drawdown.breached_controller_id ?? 'limit'}`
      : `${formatUsdt(drawdown?.global_drawdown_quote)} / ${formatUsdt(drawdown?.max_global_drawdown_quote)}`
    whatParts.push(`Drawdown protection triggered (${detail}).`)
    impactParts.push('Quoting is blocked to protect account capital from further realized or unrealized losses.')
    addSection(
      'escalate',
      [
        'Open Capital Protection to verify which controller breached its drawdown limit.',
        'Review exposure and escalate to Engineering (or use Demo Drawdown Re-arm in Administration if verified).',
      ],
      ['Do not reset protective state blindly without confirming venue exposure.'],
    )
    blockers.push({
      label: 'Drawdown Limit',
      detail,
      technicalCode: drawdown?.reason_code ?? drawdown?.breached_controller_id ?? undefined,
    })
  }

  // 3. Status freshness / session lifecycle / per-market quote evidence
  const statusObs = model.observation.status
  const opStatus = mandate.operationalStatus
  const ownerUnavailable = model.task?.runtime?.ownerAvailable === false
  const liqMismatch = model.observation.liquiditySessionMismatch === true

  if (
    statusObs === 'stale' ||
    opStatus === 'STALE' ||
    statusObs === 'session_mismatch' ||
    statusObs === 'unknown' ||
    (opStatus === 'UNKNOWN' && !waitingForMarket) ||
    ownerUnavailable ||
    liqMismatch
  ) {
    unverified = true
    const reasonLabel =
      statusObs === 'session_mismatch' || liqMismatch
        ? 'session or generation mismatch'
        : ownerUnavailable
          ? 'owner unavailable'
          : statusObs === 'stale' || opStatus === 'STALE'
            ? 'STALE'
            : 'unverified'
    const statusTs = formatUtcTime(model.observation.observedAt ?? mandate.observedAt)
    const liqTs = formatUtcTime(model.observation.liquidityObservedAt)
    const timeDetail = [
      statusTs ? `status ${statusTs}` : null,
      liqTs ? `liquidity ${liqTs}` : null,
    ]
      .filter(Boolean)
      .join(', ')

    whatParts.push(
      `Operational state is ${reasonLabel}${timeDetail ? ` (last observed: ${timeDetail})` : ''}.`,
    )
    impactParts.push('Live quoting and risk status cannot be confirmed until fresh matching observations arrive.')
    addSection('watch', [
      'Click Refresh and check service diagnostics before assuming quoting is healthy or zero.',
    ])
    blockers.push({
      label: 'Unverified Data',
      detail: timeDetail ? `${reasonLabel} (${timeDetail})` : reasonLabel,
      technicalCode: statusObs,
    })
  } else if (opStatus === 'STARTING' || opStatus === 'STOPPING') {
    whatParts.push(`Session is ${opStatus}. Pending lifecycle transition is in progress.`)
    impactParts.push('Quoting is not evaluated as a running session while the session is transitioning.')
    addSection('watch', ['Wait for the session transition to complete and refresh status if it stalls.'])
    blockers.push({
      label: `Session ${opStatus}`,
      detail: `Session is currently ${opStatus}`,
    })
  } else if (opStatus === 'RUNNING' || (opStatus === 'UNKNOWN' && waitingForMarket)) {
    const expectedMarkets: string[] =
      mandate.activeMarketMode === 'spot'
        ? ['spot']
        : mandate.activeMarketMode === 'perpetual'
          ? ['perpetual']
          : mandate.activeMarketMode === 'both'
            ? ['spot', 'perpetual']
            : model.task?.expectedMarkets && model.task.expectedMarkets.length > 0
              ? model.task.expectedMarkets
              : liquidityMarkets.map((m) => m.market)

    if (expectedMarkets.length === 0) {
      unverified = true
      whatParts.push('Running session has no verified market quote observations yet (unverified).')
      impactParts.push('Cannot confirm active two-sided quoting without observed market data.')
      addSection('watch', ['Refresh Overview and verify liquidity observations are arriving for the active session.'])
      blockers.push({
        label: 'Unverified Markets',
        detail: 'No observed liquidity markets for running session',
      })
    } else {
      let twoSidedCount = 0
      for (const expectedMarket of expectedMarkets) {
        const marketView = liquidityMarkets.find((m) => m.market === expectedMarket)
        if (!marketView) {
          unverified = true
          const mLabel = marketLabel(expectedMarket)
          whatParts.push(`${mLabel} quote observation is missing or unverified for this running session.`)
          impactParts.push(`Cannot confirm whether ${mLabel} is quoting two-sided.`)
          addSection('watch', [`Refresh Overview and check ${mLabel} liquidity observations.`])
          blockers.push({
            label: `${mLabel} Missing`,
            detail: `Expected ${mLabel} market absent from liquidity snapshot`,
          })
          continue
        }

        const classified = classifyMarketQuote(
          marketView,
          model.observation.liquidityObservedAt ?? null,
        )
        if (classified.kind === 'two_sided') {
          twoSidedCount += 1
        } else {
          if (classified.kind === 'unverified') unverified = true
          if (classified.hasQuoteDeficit) hasQuoteDeficit = true
          if (classified.what) whatParts.push(classified.what)
          if (classified.impact) impactParts.push(classified.impact)
          addSection(classified.severity, classified.steps, classified.doNot)
          blockers.push(...classified.blockers)
        }
      }
      allExpectedTwoSided = twoSidedCount === expectedMarkets.length
    }
  }

  // 4. Spot Outflow policy guard (Watch when only expected policy restriction is active)
  if (outflowBlocked) {
    const windowText = outflow?.policy?.window_seconds
      ? ` over the rolling ${formatWindowDuration(outflow.policy.window_seconds)} window`
      : ''
    const budget = `net outflow ${formatUsdt(outflow?.recorded_net_outflow_quote)}, reserved ${formatUsdt(outflow?.reserved_quote)}, limit ${formatUsdt(outflow?.policy?.max_net_outflow_quote)}`
    const spotSla = lowSlaMarkets.find((m) => m.market === 'spot')
    const spotMarket = liquidityMarkets.find((m) => m.market === 'spot')
    const spotCountsText =
      spotMarket && spotMarket.buyOrderCount !== null && spotMarket.sellOrderCount !== null
        ? ` (observed Spot orders: ${spotMarket.buyOrderCount} BUY / ${spotMarket.sellOrderCount} SELL)`
        : ''

    whatParts.push(`Spot Outflow is blocking new Spot BUY orders (${budget}${windowText})${spotCountsText}.`)
    if (spotSla && spotSla.coverageFraction !== null && spotSla.coverageTargetFraction !== null) {
      whatParts.push(
        `Observed 30m eligible coverage is ${formatPercentage(spotSla.coverageFraction)} (target ${formatPercentage(spotSla.coverageTargetFraction)}).`,
      )
    }
    impactParts.push('New Spot BUY orders require available outflow capacity. SELL admission remains subject to its own checks.')
    addSection(
      'watch',
      [
        'Open Capital Protection to review the Spot Outflow rolling window and remaining allowance.',
        'Monitor available allowance as fills expire and reservations change.',
      ],
      ['Avoid stopping the session, resetting protective state, or raising limits solely because the Spot Outflow limit is active.'],
    )
    blockers.push({
      label: 'Spot Outflow',
      detail: `${budget}${windowText}`,
      technicalCode: outflow?.reason_code ?? 'spot_outflow_buy_blocked',
    })
  }

  // 5. Quote Guard unverified / recovering / blocked
  if (quoteGuardsActive.length > 0) {
    const allRecovering = quoteGuardsActive.every(
      (m) => m.quote_guard?.reason_code === 'guard_recovering',
    )
    if (allRecovering) backendManagedRecovery = true

    const guardList = quoteGuardsActive
      .map((m) => `${m.pair} (${m.quote_guard?.reason_code ?? 'unverified'})`)
      .join(', ')

    const guardTs =
      quoteGuardsActive[0]?.quote_guard?.evaluated_at ??
      statusData?.observation?.observed_at ??
      model.observation.observedAt ??
      null
    const liqTs =
      model.observation.liquidityObservedAt ??
      liquidityMarkets.find((m) => m.observedAt)?.observedAt ??
      null
    const guardTimeLabel = formatUtcTime(guardTs)
    const liqTimeLabel = formatUtcTime(liqTs)
    const separateTimestampsNote =
      guardTimeLabel && liqTimeLabel && guardTimeLabel !== liqTimeLabel
        ? ` Status guard observed at ${guardTimeLabel}; latest liquidity sample at ${liqTimeLabel} (do not infer guard reopened from liquidity alone).`
        : ''

    whatParts.push(
      allRecovering
        ? `Quote Guard is recovering (re-verifying market observations) on ${guardList}.${separateTimestampsNote}`
        : `Quote Guard is restricting or unverified on ${guardList} (pending cancellations or working orders may still be in flight).${separateTimestampsNote}`,
    )
    impactParts.push('Order admission stays cautious until Quote Guard verifies live book prices.')
    addSection('watch', [
      'Check Capital Protection → Policy rules; if Quote Guard remains blocked or recovering for more than a few minutes, copy an Incident Bundle for Engineering.',
    ])
    for (const m of quoteGuardsActive) {
      blockers.push({
        label: `Quote Guard (${m.market} ${m.pair})`,
        detail: `deviation ${m.quote_guard?.deviation_bps ?? '—'} bps · mode ${m.quote_guard?.mode ?? 'unknown'}`,
        technicalCode: m.quote_guard?.reason_code ?? 'unverified',
      })
    }
  }

  // 6. Reconciliation unavailable or overdue
  if (
    reconciliation &&
    (reconciliation.state === 'unavailable' ||
      reconciliation.state === 'mismatch' ||
      reconciliation.state === 'incomplete' ||
      reconciliation.isOverdue)
  ) {
    const recSeverity: TriageSeverity = reconciliation.state === 'mismatch' ? 'action' : 'watch'
    const reasonSuffix = reconciliation.overdueLabel ? ` (${reconciliation.overdueLabel})` : ''
    whatParts.push(reconciliation.previousState
      ? 'A previous session check found differences with OKX.'
      : `Exchange Reconciliation is ${reconciliation.state ?? 'overdue'}${reasonSuffix}.`)
    impactParts.push('Local bot order and fill records have not been freshly verified against OKX.')
    addSection(recSeverity, [
      'Click Request Reconciliation (safe read-only check; does not place or cancel orders) to verify local state against the exchange.',
    ])
  }

  // 7. Independent Stale positions / stale balances (always preserved, even in Spot-only mode)
  if (stalePositions.length > 0) {
    const staleDesc = stalePositions
      .map(
        (p) =>
          `${p.pair} ${p.side} ${p.amount}${p.observedAt ? ` (last observed ${formatUtcDateTime(p.observedAt)})` : ''}`,
      )
      .join(', ')
    whatParts.push(`Retained Perpetual position data is STALE: ${staleDesc}.`)
    impactParts.push('Displayed Perpetual PnL and position size are outdated and may not reflect current venue exposure.')
    addSection(
      'watch',
      [],
      ['Verify stale Perpetual position numbers on the exchange or through Exchange Reconciliation before deciding whether to stop the session.'],
    )
  }

  if (staleBalances.length > 0) {
    const assets = Array.from(new Set(staleBalances.map((b) => b.currency.toUpperCase()))).join(', ')
    whatParts.push(`Balance snapshot is stale or missing latest data for: ${assets}.`)
    impactParts.push('Available balance figures may lag actual exchange wallet balances.')
    addSection('watch', [
      'Click Refresh or open Account Balances to inspect observation timestamps before placing session changes.',
    ])
  }

  // Sort sections so higher-severity guidance always appears first
  rankedSections.sort((a, b) => SEVERITY_RANK[b.severity] - SEVERITY_RANK[a.severity])
  const steps = Array.from(new Set(rankedSections.flatMap((s) => s.steps))).slice(0, 4)
  const doNot = Array.from(new Set(rankedSections.flatMap((s) => s.doNot))).slice(0, 3)

  // Default state (STOPPED or verified two-sided RUNNING)
  if (whatParts.length === 0) {
    if (opStatus === 'STOPPED') {
      whatParts.push('Session is STOPPED. No market-making session is currently running.')
      impactParts.push('The bot is idle and not placing new quotes; any existing exchange positions remain untouched.')
      steps.push('Open Session when you are ready to start a new market-making session.')
    } else {
      const obsLabel = formatUtcTime(
        model.observation.liquidityObservedAt ??
          liquidityMarkets.find((m) => m.observedAt)?.observedAt ??
          model.observation.observedAt,
      )
      whatParts.push(
        `Two-sided quoting is active on all observed session markets${obsLabel ? ` (observed ${obsLabel})` : ''}.`,
      )
      impactParts.push('Current live observations show active BUY and SELL orders with no active operational blockers.')
      steps.push('Continue normal monitoring; no operator action is required right now.')
    }
  }

  if (doNot.length === 0 && severity !== 'normal') {
    doNot.push('Do not reset recovery state or disconnect exchange keys to bypass normal risk limits.')
  }

  return {
    severity,
    what: whatParts.join(' '),
    impact: impactParts.join(' '),
    steps: steps.slice(0, 4),
    doNot: doNot.slice(0, 3),
    blockers,
    hasQuoteDeficit,
    allExpectedTwoSided,
    backendManagedRecovery,
    unverified,
  }
}

export interface QuoteRecoveryConfirmationState {
  scopeKey: string | null
  hadQuoteDeficit: boolean
  verifyingSinceObservedAtMs: number | null
  lastObservedAtMs: number | null
}

export interface QuoteRecoverySnapshotMeta {
  botId: string | null
  ownerId: string | null
  sessionId: string | null
  generation: number | null
  marketsKey: string
  observedAt: string | null
}

const MAX_RECOVERY_GAP_MS = 5000

export function createQuoteRecoveryState(): QuoteRecoveryConfirmationState {
  return {
    scopeKey: null,
    hadQuoteDeficit: false,
    verifyingSinceObservedAtMs: null,
    lastObservedAtMs: null,
  }
}

/**
 * P2 two-sample recovery confirmation (in-memory only, never delays new alerts or escalations).
 * After a quote deficit, the 1st valid two-sided sample reports Watch ("Quotes restored · verifying");
 * the 2nd valid two-sided sample with a strictly newer observed_at (within 5s) returns Normal.
 */
export function applyQuoteRecoveryConfirmation(
  prev: QuoteRecoveryConfirmationState,
  finding: TriageFinding,
  meta: QuoteRecoverySnapshotMeta,
): { state: QuoteRecoveryConfirmationState; finding: TriageFinding } {
  const scopeKey = [
    meta.botId ?? '',
    meta.ownerId ?? '',
    meta.sessionId ?? '',
    meta.generation ?? '',
    meta.marketsKey,
  ].join('|')
  const observedAtMs = meta.observedAt ? Date.parse(meta.observedAt) : NaN
  const validTimestamp = Number.isFinite(observedAtMs)

  // Reset confirmation memory on scope change, invalid/unverified data, or backend-managed recovery
  if (
    prev.scopeKey !== scopeKey ||
    !validTimestamp ||
    finding.unverified ||
    finding.backendManagedRecovery
  ) {
    const nextState: QuoteRecoveryConfirmationState = {
      scopeKey,
      hadQuoteDeficit: Boolean(finding.hasQuoteDeficit && validTimestamp && !finding.unverified),
      verifyingSinceObservedAtMs: null,
      lastObservedAtMs: validTimestamp ? observedAtMs : null,
    }
    return { state: nextState, finding }
  }

  // Never delay escalate or action alerts
  if (finding.severity === 'escalate' || finding.severity === 'action') {
    return {
      state: {
        scopeKey,
        hadQuoteDeficit: Boolean(finding.hasQuoteDeficit),
        verifyingSinceObservedAtMs: null,
        lastObservedAtMs: Math.max(prev.lastObservedAtMs ?? observedAtMs, observedAtMs),
      },
      finding,
    }
  }

  // Record active quote deficit
  if (finding.hasQuoteDeficit) {
    return {
      state: {
        scopeKey,
        hadQuoteDeficit: true,
        verifyingSinceObservedAtMs: null,
        lastObservedAtMs: Math.max(prev.lastObservedAtMs ?? observedAtMs, observedAtMs),
      },
      finding,
    }
  }

  // Two-sided normal sample after a quote deficit
  if (finding.severity === 'normal' && finding.allExpectedTwoSided && prev.hadQuoteDeficit) {
    // Clear confirmation if gap > 5s from previous observation
    if (prev.lastObservedAtMs !== null && observedAtMs - prev.lastObservedAtMs > MAX_RECOVERY_GAP_MS) {
      return {
        state: {
          scopeKey,
          hadQuoteDeficit: false,
          verifyingSinceObservedAtMs: null,
          lastObservedAtMs: observedAtMs,
        },
        finding,
      }
    }

    const late = prev.lastObservedAtMs !== null && observedAtMs <= prev.lastObservedAtMs
    if (late || prev.verifyingSinceObservedAtMs === null) {
      const waitingForFirst = late && prev.verifyingSinceObservedAtMs === null
      return {
        state: late ? prev : {
          ...prev,
          verifyingSinceObservedAtMs: observedAtMs,
          lastObservedAtMs: observedAtMs,
        },
        finding: {
          ...finding,
          severity: 'watch',
          what: waitingForFirst ? 'Quote recovery is unconfirmed.' : 'Quotes restored · verifying.',
          impact: waitingForFirst
            ? 'The liquidity snapshot is no newer than the last observed deficit.'
            : 'Two-sided quotes have returned; waiting for one additional fresh sample to confirm stability.',
          steps: ['Continue monitoring until two fresh two-sided samples confirm recovery.'],
        },
      }
    }

    // 2nd valid two-sided sample with strictly newer observed_at within 5s → confirmed Normal
    return {
      state: {
        scopeKey,
        hadQuoteDeficit: false,
        verifyingSinceObservedAtMs: null,
        lastObservedAtMs: observedAtMs,
      },
      finding,
    }
  }

  // Other watch findings (e.g. stale position) or initial normal open
  return {
    state: {
      ...prev,
      verifyingSinceObservedAtMs: null,
      scopeKey,
      lastObservedAtMs: Math.max(prev.lastObservedAtMs ?? observedAtMs, observedAtMs),
    },
    finding,
  }
}
