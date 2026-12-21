import type { components } from '../../core/api/schema'
import { formatUtcDateTime } from '../../shared/utils/dateTime'
import { formatPercentage, formatUsdt, formatWindowDuration } from '../../shared/utils/formatters'
import type { IncidentBundleBlocker } from '../../shared/utils/incidentBundle'
import type { OverviewModel } from './model'
import type { CapitalRiskView, LiquidityMarketView, MandateView } from './supplement'

export interface TriageReconciliationSummary {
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
  const steps: string[] = []
  const doNot: string[] = []
  const blockers: IncidentBundleBlocker[] = []

  const recovery = statusData?.recovery
  const drawdown = model.risk.drawdown ?? statusData?.drawdown
  const outflow = model.risk.spotOutflow ?? statusData?.spot_outflow
  const statusFresh = model.observation.status === 'fresh'

  const outflowBlocked = Boolean(
    statusFresh && outflow?.ready && !outflow.stale && outflow.buy_allowed === false,
  )
  const drawdownBlocked = Boolean(
    statusFresh &&
      drawdown?.ready &&
      !drawdown.stale &&
      (drawdown.breached_controller_id ||
        drawdown.reason_code === 'drawdown_global_limit' ||
        drawdown.reason_code === 'drawdown_controller_limit'),
  )
  const oneSidedMarkets = liquidityMarkets.filter(
    (m) =>
      !m.twoSided &&
      ((m.buyOrderCount === 0 && (m.sellOrderCount ?? 0) > 0) ||
        (m.sellOrderCount === 0 && (m.buyOrderCount ?? 0) > 0)),
  )
  const lowSlaMarkets = liquidityMarkets.filter(
    (m) =>
      m.coverageFraction !== null &&
      m.coverageTargetFraction !== null &&
      m.coverageFraction < m.coverageTargetFraction - 0.05,
  )
  const quoteGuardsRecovering = (statusData?.markets ?? []).filter(
    (m) => m.quote_guard && (!m.quote_guard.ready || Boolean(m.quote_guard.reason_code)),
  )
  const stalePositions = capital.positions.filter((p) => p.stale)
  const staleBalances = model.accounts
    .flatMap((a) => a.balances)
    .filter((b) => b.observation === 'stale' || b.stale || b.present_in_latest_snapshot === false)

  // 1. Halted / Recovery required
  if (recovery?.halted) {
    severity = maxSeverity(severity, 'escalate')
    const recoveryReason = recovery.cause?.current_reason_code ?? null
    whatParts.push(
      `Trading is halted for safety recovery (${recoveryReason ?? 'recovery lock active'}).`,
    )
    impactParts.push('No new quotes are placed until the recovery lock is reviewed and cleared.')
    steps.push('Open Administration → Incident Recovery to inspect blockers before starting any new session.')
    steps.push('Copy an Incident Bundle and share it with Engineering if the root cause is unclear.')
    doNot.push('Do not bypass or reset recovery state without verifying open orders and venue balances first.')
    blockers.push({
      label: 'Recovery Halt',
      detail: recovery.detail ?? 'Trading halted pending recovery verification',
      technicalCode: recoveryReason ?? undefined,
    })
  }

  // 2. Drawdown breach
  if (drawdownBlocked) {
    severity = maxSeverity(severity, 'escalate')
    whatParts.push(
      `Drawdown protection triggered (${formatUsdt(drawdown?.global_drawdown_quote)} / ${formatUsdt(drawdown?.max_global_drawdown_quote)}).`,
    )
    impactParts.push('Quoting is blocked to protect account capital from further realized or unrealized losses.')
    steps.push('Open Capital Protection to verify which controller breached its drawdown limit.')
    steps.push('Review exposure and escalate to Engineering (or use Demo Drawdown Re-arm in Administration if verified).')
    doNot.push('Do not reset protective state blindly without confirming venue exposure.')
    blockers.push({
      label: 'Drawdown Limit',
      detail: `${formatUsdt(drawdown?.global_drawdown_quote)} / ${formatUsdt(drawdown?.max_global_drawdown_quote)}`,
      technicalCode: drawdown?.reason_code ?? drawdown?.breached_controller_id ?? undefined,
    })
  }

  // 3. Spot Outflow and independently observed quoting and coverage
  if (outflowBlocked) {
    severity = maxSeverity(severity, 'action')
    const windowText = outflow?.policy?.window_seconds
      ? ` over the rolling ${formatWindowDuration(outflow.policy.window_seconds)} window`
      : ''
    const budget = `net outflow ${formatUsdt(outflow?.recorded_net_outflow_quote)}, reserved ${formatUsdt(outflow?.reserved_quote)}, limit ${formatUsdt(outflow?.policy?.max_net_outflow_quote)}`
    const spotSla = lowSlaMarkets.find((m) => m.market === 'spot')

    whatParts.push(`Spot Outflow is blocking new Spot BUY orders (${budget}${windowText}).`)
    if (spotSla && spotSla.coverageFraction !== null && spotSla.coverageTargetFraction !== null) {
      whatParts.push(
        `Observed 30m eligible coverage is ${formatPercentage(spotSla.coverageFraction)} (target ${formatPercentage(spotSla.coverageTargetFraction)}).`,
      )
    }
    impactParts.push('New Spot BUY orders require available outflow capacity. SELL admission remains subject to its own checks.')
    steps.push('Open Capital Protection to review the Spot Outflow rolling window and remaining allowance.')
    steps.push(
      'Monitor available allowance as fills expire and reservations change. Review bound policy compatibility with Engineering if a limit change is needed.',
    )
    doNot.push('Avoid stopping the session or running Incident Recovery solely because the Spot Outflow limit is active.')
    blockers.push({
      label: 'Spot Outflow',
      detail: `${budget}${windowText}`,
      technicalCode: outflow?.reason_code ?? 'spot_outflow_buy_blocked',
    })
  }

  if (oneSidedMarkets.length > 0 && mandate.operationalStatus === 'RUNNING') {
    severity = maxSeverity(severity, 'action')
    const names = oneSidedMarkets.map((m) => `${m.pair ?? m.market} (${m.market})`).join(', ')
    const sides = oneSidedMarkets.map((m) =>
      `${m.pair ?? m.market} is ONE-SIDED (${m.buyOrderCount === 0 ? 'SELL' : 'BUY'} only)`,
    ).join(', ')
    whatParts.push(`Observed quoting: ${sides}.`)
    impactParts.push('An empty quote side prevents two-sided quoting in the current observation.')
    steps.push('Inspect Quote details and Capital Protection to check whether a balance limit or Quote Guard is blocking the empty side.')
    blockers.push({
      label: 'One-Sided Market',
      detail: names,
    })
  }

  // 4. Quote Guard unverified / recovering
  if (quoteGuardsRecovering.length > 0) {
    severity = maxSeverity(severity, 'watch')
    const guardList = quoteGuardsRecovering
      .map((m) => `${m.pair} (${m.quote_guard?.reason_code ?? 'unverified'})`)
      .join(', ')
    whatParts.push(`Quote Guard is re-verifying market observations on ${guardList}.`)
    impactParts.push('Order admission stays cautious until Quote Guard finishes verifying live book prices.')
    steps.push('Check Capital Protection → Policy rules; if guard_recovering persists for more than a few minutes, copy an Incident Bundle for Engineering.')
    for (const m of quoteGuardsRecovering) {
      blockers.push({
        label: `Quote Guard (${m.market} ${m.pair})`,
        detail: `deviation ${m.quote_guard?.deviation_bps ?? '—'} bps · mode ${m.quote_guard?.mode ?? 'unknown'}`,
        technicalCode: m.quote_guard?.reason_code ?? 'unverified',
      })
    }
  }

  // 5. Reconciliation unavailable or overdue
  if (
    reconciliation &&
    (reconciliation.state === 'unavailable' ||
      reconciliation.state === 'mismatch' ||
      reconciliation.state === 'incomplete' ||
      reconciliation.isOverdue)
  ) {
    severity = maxSeverity(severity, reconciliation.state === 'mismatch' ? 'action' : 'watch')
    const reasonSuffix = reconciliation.overdueLabel ? ` (${reconciliation.overdueLabel})` : ''
    whatParts.push(`Exchange Reconciliation is ${reconciliation.state ?? 'overdue'}${reasonSuffix}.`)
    impactParts.push('Local bot order and fill records have not been freshly verified against OKX.')
    steps.push('Click Request Reconciliation (safe read-only check; does not place or cancel orders) to verify local state against the exchange.')
  }

  // 6. Stale positions / stale balances
  if (stalePositions.length > 0) {
    severity = maxSeverity(severity, 'watch')
    const staleDesc = stalePositions
      .map(
        (p) =>
          `${p.pair} ${p.side} ${p.amount}${p.observedAt ? ` (last observed ${formatUtcDateTime(p.observedAt)})` : ''}`,
      )
      .join(', ')
    whatParts.push(`Retained Perpetual position data is STALE: ${staleDesc}.`)
    impactParts.push('Displayed Perpetual PnL and position size are outdated and may not reflect current venue exposure.')
    doNot.push('Verify stale Perpetual position numbers on the exchange or through Exchange Reconciliation before deciding whether to stop the session.')
  }

  if (staleBalances.length > 0) {
    severity = maxSeverity(severity, 'watch')
    const assets = Array.from(new Set(staleBalances.map((b) => b.currency.toUpperCase()))).join(', ')
    whatParts.push(`Balance snapshot is stale or missing latest data for: ${assets}.`)
    impactParts.push('Available balance figures may lag actual exchange wallet balances.')
    steps.push('Click Refresh or open Account Balances to inspect observation timestamps before placing session changes.')
  }

  // Default healthy state
  if (whatParts.length === 0) {
    if (mandate.operationalStatus === 'STOPPED') {
      whatParts.push('No market-making session is currently running.')
      impactParts.push('The bot is idle and not placing new quotes; any existing exchange positions remain untouched.')
      steps.push('Open Session when you are ready to start a new market-making session.')
    } else {
      whatParts.push('All risk guards, two-sided quoting, and live data feeds look healthy.')
      impactParts.push('Liquidity is being quoted normally within configured spread and risk limits.')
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
    steps: Array.from(new Set(steps)).slice(0, 4),
    doNot: Array.from(new Set(doNot)).slice(0, 3),
    blockers,
  }
}
