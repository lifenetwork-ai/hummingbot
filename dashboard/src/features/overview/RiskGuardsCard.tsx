import { useEffect, useState } from 'react'
import { AlertCircle, AlertTriangle, ChevronDown, Info, ShieldCheck } from 'lucide-react'
import type { components } from '../../core/api/schema'
import { quoteSideActivity, type ObservationState, type OverviewModel } from './model'
import { assessRiskRules, type RiskRuleState } from './risk-assessment'
import { ThresholdBar } from './visuals/ThresholdBar'
import { Badge } from '../../shared/components/Badge'
import { GlossaryTooltip } from '../../shared/components/GlossaryTooltip'
import { cn } from '../../shared/utils/cn'
import { formatUtcDateTime } from '../../shared/utils/dateTime'
import { formatDuration, formatSpread, formatUsdt, formatWindowDuration, stripTrailingPeriod } from '../../shared/utils/formatters'
import { humanizeReasonCode } from '../../shared/utils/glossary'

export interface RiskGuardsCardProps {
  status?: components['schemas']['StatusResponseOutput'] | null
  observation: ObservationState
  isLoading?: boolean
  className?: string
  marketPolicies?: OverviewModel['risk']['marketPolicies']
  risk?: OverviewModel['risk']
  positions?: OverviewModel['positionMarkets']
  /** Limit → current list từ OverviewSupplement.risk_rules, render ở đầu dialog. */
  ruleLimits?: React.ReactNode
  /** Optional Incident Bundle copy button rendered inside the Capital Protection drawer. */
  incidentBundleAction?: React.ReactNode
}

function formatDiagnosisAction(rawAction: string): string {
  const cleaned = stripTrailingPeriod(rawAction)
  return cleaned.replace(
    /;\s*contact support if unresolved$/i,
    '; check Exchange Reconciliation and copy an Incident Bundle for Engineering if unresolved',
  )
}

function parseOrNull(value: string | null | undefined): number | null {
  if (value === null || value === undefined || value === '') return null
  const num = parseFloat(value)
  return Number.isFinite(num) ? num : null
}

function riskStateLabel(state: RiskRuleState): string {
  if (state === 'blocked') return 'Blocker'
  if (state === 'clear') return 'No blocker reported'
  return 'Unverified'
}

function statusBadgeTone(current: boolean, blocked: boolean, warn = false): 'neutral' | 'danger' | 'warning' | 'success' {
  if (!current) return 'neutral'
  if (blocked) return 'danger'
  if (warn) return 'warning'
  return 'success'
}

function SpotBuyWait({ until }: { until: number }) {
  const [now, setNow] = useState(() => Date.now())
  const waiting = until > now
  useEffect(() => {
    if (!waiting) return
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [waiting])

  if (!waiting) return <p>Awaiting a fresh allowance check.</p>
  const seconds = Math.ceil((until - now) / 1000)
  return (
    <p>
      Estimated wait for this amount <strong className="font-mono tabular-nums">{formatDuration(seconds)}</strong>
      {' '}({seconds >= 3600 ? 'hh:mm:ss' : 'mm:ss'}), assuming no new fills and unchanged reservations.
    </p>
  )
}

/**
 * Risk policy observations inside the Capital Protection drawer.
 * Uses a calm, readable typographic scale and optional section filter pills (All / Limits / Policy rules).
 */
export function RiskGuardsCard({
  status,
  observation,
  isLoading,
  className,
  marketPolicies,
  risk,
  positions,
  ruleLimits,
  incidentBundleAction,
}: RiskGuardsCardProps) {
  const [sectionView, setSectionView] = useState<'all' | 'limits' | 'policies'>('all')
  const assessment = assessRiskRules(status, observation, {
    drawdown: risk?.drawdown ?? status?.drawdown,
    spotOutflow: risk?.spotOutflow ?? status?.spot_outflow,
  })
  const markets = status?.markets ?? []
  const quoteRules = assessment.rules.filter((rule) => rule.kind === 'quote_guard')
  const drawdownRule = assessment.rules.find((rule) => rule.kind === 'drawdown')!
  const outflowRule = assessment.rules.find((rule) => rule.kind === 'spot_outflow')!
  const drawdown = risk?.drawdown ?? status?.drawdown
  const outflow = risk?.spotOutflow ?? status?.spot_outflow
  const quoteDeviationLimitByMarket = new Map(
    (status?.overview?.risk_rules?.value ?? [])
      .filter((r) => r.rule_id === 'quote_deviation' && r.market && r.upper_limit)
      .map((r) => [r.market!, r.upper_limit!]),
  )

  const policies = marketPolicies !== undefined
    ? marketPolicies
    : risk?.marketPolicies !== undefined
      ? risk.marketPolicies
      : (status?.markets ?? []).map((market) => ({
          market: market.market,
          pair: market.pair,
          connector: market.connector,
          observation: observation === 'fresh' ? ('fresh' as const) : ('unknown' as const),
          ready: market.ready,
          admitted: market.admitted,
          reason: market.reason,
          inventory: market.inventory_skew,
          guard: market.quote_guard,
          spreadPolicy: market.spread_policy,
          sideEvidence: status?.quote_activity?.[market.market]?.sides ?? null,
          positions: (positions ?? []).filter((pos) => pos.market === market.market),
        }))

  const drawdownCurrent = drawdownRule.state !== 'unverified'
  const outflowCurrent = outflowRule.state !== 'unverified'
  const buyLimitOff = outflow?.buy_limit_enabled === false
  const drawdownBlocked = drawdownRule.state === 'blocked'
  const outflowBlocked = outflowRule.state === 'blocked'
  const allowance = formatUsdt(outflow?.remaining_quote)
  const requiredBuy = formatUsdt(outflow?.next_buy_required_quote)
  // Check for a positive mantissa without converting the quote amount to a float.
  const positiveBuy = requiredBuy !== '—' && /^\+?[0.]*[1-9]/.test(outflow?.next_buy_required_quote ?? '')
  const hasDeniedBuy = !buyLimitOff && outflowCurrent && outflow?.last_buy_denial === 'spot_outflow_limit' &&
    outflow.pending_terminal_orders === 0 &&
    (outflow.reason_code == null || outflow.reason_code === 'spot_outflow_limit') &&
    Date.parse(outflow.observed_at ?? '') <= Date.now() && allowance !== '—' && positiveBuy
  const buyEstimate = outflow?.next_buy_at_ms
  const canEstimate = hasDeniedBuy && buyEstimate != null && Number.isSafeInteger(buyEstimate) && buyEstimate > 0

  const drawdownCurrentNum = drawdownCurrent ? parseOrNull(drawdown?.global_drawdown_quote) : null
  const drawdownMaxNum = parseOrNull(drawdown?.max_global_drawdown_quote)
  const drawdownRatio = drawdownCurrentNum !== null && drawdownMaxNum !== null && drawdownMaxNum > 0
    ? drawdownCurrentNum / drawdownMaxNum
    : 0
  const isDrawdownWarn = drawdownRatio >= 0.7 && !drawdownBlocked

  const outflowCurrentNum = outflowCurrent ? parseOrNull(outflow?.recorded_net_outflow_quote) : null
  const outflowMaxNum = buyLimitOff ? null : parseOrNull(outflow?.policy?.max_net_outflow_quote)
  const outflowRatio = outflowCurrentNum !== null && outflowMaxNum !== null && outflowMaxNum > 0
    ? outflowCurrentNum / outflowMaxNum
    : 0
  const isOutflowWarn = outflowRatio >= 0.7 && !outflowBlocked

  const hasViolations = assessment.violationCount > 0
  const hasWarnings = isOutflowWarn || isDrawdownWarn

  const warningLabel = isOutflowWarn
    ? `Spot Outflow at ${(outflowRatio * 100).toFixed(1)}% of limit`
    : isDrawdownWarn
      ? `Global Drawdown at ${(drawdownRatio * 100).toFixed(1)}% of limit`
      : null

  const showLimits = Boolean(ruleLimits) && (sectionView === 'all' || sectionView === 'limits')
  const showPolicies = sectionView === 'all' || sectionView === 'policies'

  return (
    <div className={cn('min-w-0 space-y-5', className)}>
      {/* Top Health Status Banner */}
      <div
        className={cn(
          'rounded-card border p-4 transition-colors',
          hasViolations
            ? 'border-app-danger/45 bg-app-danger/10'
            : hasWarnings
              ? 'border-app-warning/45 bg-app-warning/10'
              : 'border-app-border/70 bg-app-surface-muted/35',
        )}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2.5">
            <span
              className={cn(
                'flex h-7 w-7 shrink-0 items-center justify-center rounded-full',
                hasViolations
                  ? 'bg-app-danger/20 text-app-danger'
                  : hasWarnings
                    ? 'bg-app-warning/20 text-app-warning'
                    : 'bg-app-success/20 text-app-success',
              )}
            >
              {hasViolations ? (
                <AlertCircle size={15} aria-hidden="true" />
              ) : hasWarnings ? (
                <AlertTriangle size={15} aria-hidden="true" />
              ) : (
                <ShieldCheck size={15} aria-hidden="true" />
              )}
            </span>
            <div>
              <p className="text-sm font-bold text-app-text">
                {hasViolations
                  ? `${assessment.violationCount} Policy Violation${assessment.violationCount > 1 ? 's' : ''}`
                  : hasWarnings
                    ? 'Policy Limit Attention'
                    : buyLimitOff ? 'Active policy checks' : 'All Policies Protected'}
              </p>
              <p className="mt-0.5 text-xs text-app-muted">
                {`${assessment.checkedCount === 0 ? '—' : assessment.violationCount} ${assessment.violationCount === 1 ? 'violation' : 'violations'} · ${assessment.checkedCount} of ${assessment.totalCount} rules checked · ${assessment.unverifiedCount} unverified`}
                {isLoading && <span className="sr-only"> Checking observations.</span>}
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {warningLabel && (
              <Badge tone="warning" size="sm">
                {warningLabel}
              </Badge>
            )}
            {incidentBundleAction}
          </div>
        </div>
      </div>

      {/* Section Filter Pills when both Limits & Policy Rules are present */}
      {ruleLimits && (
        <div className="inline-flex rounded-button border border-app-border bg-app-bg p-0.5 text-xs" role="group" aria-label="Filter capital protection sections">
          {([
            ['all', 'All'],
            ['limits', 'Configured limits'],
            ['policies', 'Policy rules'],
          ] as const).map(([key, label]) => (
            <button
              key={key}
              type="button"
              aria-pressed={sectionView === key}
              onClick={() => setSectionView(key)}
              className={cn(
                'rounded-button px-3 py-1 font-semibold transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action',
                sectionView === key
                  ? 'bg-app-action text-white'
                  : 'text-app-muted hover:text-app-text',
              )}
            >
              {label}
            </button>
          ))}
        </div>
      )}

      {/* Configured Limits Heatmap Grid */}
      {showLimits && (
        <section aria-label="Configured limits" className="space-y-3">
          <div className="flex items-center justify-between">
            <h3 className="text-xs font-bold uppercase tracking-wider text-app-muted">
              Configured limits (limit → current)
            </h3>
          </div>
          {ruleLimits}
        </section>
      )}

      {/* Policy Rules */}
      {showPolicies && (
        <div className="space-y-4">
          {markets.map((market, index) => {
            const guard = market.quote_guard
            const rule = quoteRules[index]!
            const guardCurrent = rule.state !== 'unverified'
            const blocked = rule.state === 'blocked'
            const deviation = guard?.deviation_bps ?? null
            const maxDeviationBps = quoteDeviationLimitByMarket.get(market.market) ?? null
            const humanizedReason = rule.reasonCode ? humanizeReasonCode(rule.reasonCode) : null
            const isConservativeBound = guard?.detail?.toLowerCase().includes('conservative_own_quantity_bound')
            return (
              <section
                key={rule.id}
                aria-labelledby={`risk-rule-${rule.id}`}
                className={cn(
                  'rounded-card border p-4 transition-colors',
                  blocked
                    ? 'border-app-danger/45 bg-app-danger/5'
                    : 'border-app-border/70 bg-app-bg/50',
                )}
              >
                <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
                  <h3 id={`risk-rule-${rule.id}`} className="inline-flex min-w-0 flex-wrap items-center gap-1.5 break-words text-sm font-bold text-app-text">
                    <span>Rule {index + 1} · {rule.label}</span>
                    <GlossaryTooltip term="quote_guard" />
                  </h3>
                  <Badge tone={statusBadgeTone(guardCurrent, blocked)} size="sm" className="gap-1.5">
                    <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-current" aria-hidden="true" />
                    {riskStateLabel(rule.state)}
                  </Badge>
                </div>

                {guard ? (
                  <div className="mt-3 space-y-3">
                    <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-3">
                      <div className="rounded-button border border-app-border/50 bg-app-surface p-2.5">
                        <span className="text-2xs font-medium uppercase tracking-wider text-app-muted">Deviation</span>
                        <p className="mt-1 font-mono text-sm font-bold tabular-nums text-app-text">
                          {deviation !== null ? formatSpread(deviation) : '—'}
                          {maxDeviationBps && (
                            <span className="block text-2xs font-normal text-app-muted">
                              Max limit: {formatSpread(maxDeviationBps)}
                            </span>
                          )}
                        </p>
                      </div>
                      <div className="rounded-button border border-app-border/50 bg-app-surface p-2.5">
                        <span className="text-2xs font-medium uppercase tracking-wider text-app-muted">Mode</span>
                        <p className="mt-1 font-mono text-sm font-semibold text-app-text">
                          {guard?.mode ?? 'unknown'}
                        </p>
                      </div>
                      {guard?.detail && (
                        <div className="col-span-2 rounded-button border border-app-border/50 bg-app-surface p-2.5 sm:col-span-1">
                          <span className="inline-flex items-center gap-1 text-2xs font-medium uppercase tracking-wider text-app-muted">
                            Boundary
                            {isConservativeBound && <GlossaryTooltip term="conservative_own_quantity_bound" iconSize={11} />}
                          </span>
                          <p className="mt-1 break-words font-mono text-xs text-app-muted" title={guard.detail}>
                            {isConservativeBound ? 'Conservative size bound' : guard.detail}
                          </p>
                        </div>
                      )}
                    </div>

                    <p className="flex items-start gap-2 text-xs leading-5 text-app-muted">
                      <Info size={13} className="mt-0.5 shrink-0 text-app-muted/80" aria-hidden="true" />
                      <span>
                        {maxDeviationBps
                          ? `Configured maximum deviation threshold is ${formatSpread(maxDeviationBps)} (from active session risk limits).`
                          : 'Maximum deviation threshold is not reported; status reflects active blockers only.'}
                      </span>
                    </p>
                  </div>
                ) : (
                  <p className="mt-2.5 text-xs text-app-muted">No quote guard observation for this market.</p>
                )}

                {humanizedReason && (
                  <div className="mt-2.5 space-y-1 rounded-button border border-app-danger/30 bg-app-danger/10 px-3 py-2 text-xs">
                    <div className="flex flex-wrap items-center gap-1.5 font-semibold text-app-danger">
                      <span>{humanizedReason.label}</span>
                      {rule.reasonCode === 'guard_recovering' && <GlossaryTooltip term="guard_recovering" />}
                    </div>
                    <p className="text-app-text">{humanizedReason.summary}</p>
                    <p className="font-mono text-2xs text-app-muted">
                      Reported reason: {humanizedReason.rawCode}
                      {guard?.detail ? ` · detail: ${guard.detail}` : ''}
                    </p>
                  </div>
                )}
              </section>
            )
          })}

          {/* Drawdown */}
          <section
            aria-labelledby="risk-drawdown-heading"
            className={cn(
              'rounded-card border p-4 transition-colors',
              drawdownBlocked
                ? 'border-app-danger/45 bg-app-danger/5'
                : isDrawdownWarn
                  ? 'border-app-warning/45 bg-app-warning/5'
                  : 'border-app-border/70 bg-app-bg/50',
            )}
          >
            <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
              <h3 id="risk-drawdown-heading" className="inline-flex items-center gap-1.5 text-sm font-bold text-app-text">
                <span>Rule {markets.length + 1} · Drawdown</span>
                <GlossaryTooltip term="global_drawdown" />
              </h3>
              <Badge tone={statusBadgeTone(drawdownCurrent, drawdownBlocked, isDrawdownWarn)} size="sm" className="gap-1.5">
                <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-current" aria-hidden="true" />
                {riskStateLabel(drawdownRule.state)}
              </Badge>
            </div>

            {drawdownBlocked && (
              <div className="mt-2.5 space-y-2">
                <p className="break-words text-xs font-semibold text-app-danger">
                  Blocker: {drawdown?.reason_code ?? 'Blocker reported'}
                </p>
                {(drawdown?.reason_code === 'drawdown_controller_limit' || drawdown?.reason_code === 'drawdown_global_limit') && (
                  <p className="rounded-button bg-app-action/10 px-3 py-2 text-xs leading-5 font-medium text-app-action">
                    A reviewed re-arm is available for this Demo drawdown stop: Admin → Incident Recovery → Drawdown Re-arm.
                    Re-arm keeps limits, peaks and history, and leaves trading stopped.
                  </p>
                )}
              </div>
            )}

            <ThresholdBar
              current={drawdownCurrentNum}
              max={drawdownMaxNum}
              currentLabel={drawdownCurrent ? formatUsdt(drawdown?.global_drawdown_quote) : '—'}
              maxLabel={drawdown?.max_global_drawdown_quote ? formatUsdt(drawdown.max_global_drawdown_quote) : null}
              className="mt-3"
            />

            <p className="mt-3 flex items-start gap-2 text-xs leading-5 text-app-muted">
              <Info size={13} className="mt-0.5 shrink-0 text-app-muted/80" aria-hidden="true" />
              <span>Global drawdown uses the covered bot V2 report peak; it does not represent the full exchange account loss.</span>
            </p>

            {drawdown?.reason_code && !drawdownBlocked && (
              <p className="mt-2 font-mono text-xs text-app-muted">Reported reason: {drawdown.reason_code}</p>
            )}
            {drawdownCurrent && drawdown?.enabled === false && (
              <p className="mt-2 text-xs text-app-muted">Policy disabled.</p>
            )}
            {!drawdownCurrent && (
              <p className="mt-2 text-xs text-app-muted">Current state unverified.</p>
            )}
          </section>

          {/* Spot Outflow */}
          <section
            aria-labelledby="risk-outflow-heading"
            className={cn(
              'rounded-card border p-4 transition-colors',
              outflowBlocked
                ? 'border-app-danger/45 bg-app-danger/5'
                : isOutflowWarn
                  ? 'border-app-warning/45 bg-app-warning/5'
                  : 'border-app-border/70 bg-app-bg/50',
            )}
          >
            <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <h3 id="risk-outflow-heading" className="inline-flex items-center gap-1.5 text-sm font-bold text-app-text">
                  <span>Rule {markets.length + 2} · Spot Outflow</span>
                  <GlossaryTooltip term="spot_outflow" />
                </h3>
                {buyLimitOff && <Badge tone="neutral" size="sm">Spot BUY limit off</Badge>}
                {outflow?.policy?.window_seconds && (
                  <Badge tone="neutral" size="sm">
                    Rolling {formatWindowDuration(outflow.policy.window_seconds)}
                  </Badge>
                )}
                {isOutflowWarn && (
                  <Badge tone="warning" size="sm">
                    Near Limit ({Math.round(outflowRatio * 100)}%)
                  </Badge>
                )}
              </div>
              <Badge tone={statusBadgeTone(outflowCurrent, outflowBlocked, isOutflowWarn || hasDeniedBuy)} size="sm" className="gap-1.5">
                <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-current" aria-hidden="true" />
                {hasDeniedBuy && !outflowBlocked ? 'Waiting for allowance' : riskStateLabel(outflowRule.state)}
              </Badge>
            </div>

            {(outflowBlocked || hasDeniedBuy) && (
              <div className={cn(
                'mt-2.5 space-y-1.5 rounded-button border px-3 py-2 text-xs',
                outflowBlocked ? 'border-app-danger/30 bg-app-danger/10' : 'border-app-warning/30 bg-app-warning/10',
              )}>
                <p className="break-words font-semibold tabular-nums">
                  {hasDeniedBuy
                    ? `Last Spot BUY proposal needed ${requiredBuy} including fees, above the remaining allowance.`
                    : `Spot BUY restricted by policy${outflow?.reason_code ? ` (${outflow.reason_code})` : ''}.`}
                </p>
                {canEstimate
                  ? <SpotBuyWait key={buyEstimate} until={buyEstimate} />
                  : <p>Estimated wait unavailable.</p>}
                <p>SELL orders have separate checks.</p>
              </div>
            )}

            {!buyLimitOff && (
              <ThresholdBar
                current={outflowCurrentNum}
                max={outflowMaxNum}
                currentLabel={outflowCurrent ? formatUsdt(outflow?.recorded_net_outflow_quote) : '—'}
                maxLabel={outflow?.policy?.max_net_outflow_quote ? formatUsdt(outflow.policy.max_net_outflow_quote) : null}
                className="mt-3"
              />
            )}

            {outflowCurrent && (
              <dl className="mt-3 grid grid-cols-2 gap-2 rounded-button border border-app-border/50 bg-app-surface p-2.5 text-2xs sm:grid-cols-3">
                <div>
                  <dt className="text-app-muted">Rolling window</dt>
                  <dd className="font-mono font-semibold text-app-text">
                    {outflow?.policy?.window_seconds ? formatWindowDuration(outflow.policy.window_seconds) : '—'}
                  </dd>
                </div>
                <div>
                  <dt className="text-app-muted">{buyLimitOff ? 'Recorded net outflow' : 'Remaining BUY allowance'}</dt>
                  <dd className="break-words font-mono font-semibold tabular-nums text-app-text">
                    {buyLimitOff ? formatUsdt(outflow?.recorded_net_outflow_quote) : allowance}
                  </dd>
                </div>
                <div>
                  <dt className="text-app-muted">Reserved by open orders</dt>
                  <dd className="font-mono font-semibold tabular-nums text-app-text">
                    {outflow?.reserved_quote ? formatUsdt(outflow.reserved_quote) : '—'}
                  </dd>
                </div>
                {!buyLimitOff && outflow?.pacing_window_ms != null && outflow.pacing_window_ms > 0 && outflow.pacing_limit_quote != null && (
                  <div className="col-span-full">
                    <dt className="text-app-muted">Pacing limit</dt>
                    <dd className="break-words font-mono font-semibold tabular-nums text-app-text">
                      {formatUsdt(outflow.pacing_limit_quote)} / {formatWindowDuration(outflow.pacing_window_ms / 1000)}
                    </dd>
                  </div>
                )}
                {outflow?.window_start_ms != null && outflow?.window_end_ms != null && (
                  <div className="col-span-2 sm:col-span-3 border-t border-app-border/40 pt-1.5 font-mono text-[10px] text-app-muted">
                    Window: {formatUtcDateTime(new Date(outflow.window_start_ms).toISOString())} → {formatUtcDateTime(new Date(outflow.window_end_ms).toISOString())}
                    {typeof outflow.fill_count === 'number' ? ` · ${outflow.fill_count} fills counted` : ''}
                  </div>
                )}
              </dl>
            )}

            <p className="mt-3 flex items-start gap-2 text-xs leading-5 text-app-muted">
              <Info size={13} className="mt-0.5 shrink-0 text-app-muted/80" aria-hidden="true" />
              {buyLimitOff
                ? <span>The rolling USDT limit and pacing are off. Balance checks and order reservations still apply.</span>
                : <span>The bar shows recorded net outflow. The BUY allowance accounts for reservations and any pacing limit. Engineering manages the limits.</span>}
            </p>

            {!outflowBlocked && !hasDeniedBuy && (
              <p className="mt-2 text-xs text-app-muted">
                {outflowCurrent ? 'Each Spot BUY is checked when submitted.' : 'Current state unverified.'}
              </p>
            )}
          </section>

          {/* Supplemental Market Policies Accordion */}
          {policies.length > 0 && (
            <details className="group min-w-0 rounded-card border border-app-border/60 bg-app-surface-muted/25 p-4">
              <summary className="flex min-h-8 cursor-pointer select-none items-center justify-between gap-3 text-xs font-bold uppercase tracking-wider text-app-muted hover:text-app-text focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action">
                <span className="min-w-0 break-words">Supplemental market policy details</span>
                <ChevronDown size={15} className="shrink-0 transition-transform group-open:rotate-180" aria-hidden="true" />
              </summary>
              <p className="mt-1.5 text-xs leading-5 text-app-muted">Additional context only; these details do not add counted rules.</p>
              <div className="mt-3.5 min-w-0 space-y-4 border-t border-app-border/50 pt-3.5">
                {policies.map((policy) => {
                  const inv = policy.inventory
                  const guard = policy.guard
                  const buyEvidence = quoteSideActivity(policy.sideEvidence, 'buy')
                  const sellEvidence = quoteSideActivity(policy.sideEvidence, 'sell')
                  return (
                    <div key={`${policy.market}:${policy.pair}`} className="min-w-0 space-y-3 border-b border-app-border/40 pb-4 last:border-0 last:pb-0">
                      <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
                        <span className="min-w-0 break-words text-sm font-bold text-app-text">
                          {policy.pair}
                          <span className="ml-1.5 text-xs font-normal uppercase text-app-muted">({policy.market} · {policy.connector})</span>
                        </span>
                        <div className="flex min-w-0 flex-wrap items-center gap-2">
                          <Badge size="sm" tone={policy.observation !== 'fresh' ? 'neutral' : policy.ready ? 'success' : policy.admitted ? 'brand' : 'warning'}>
                            {policy.observation !== 'fresh' ? 'NO DATA' : policy.ready ? 'Ready' : policy.admitted ? 'Admitted' : 'Not admitted'}
                          </Badge>
                          {policy.reason && (
                            <span className="inline-flex items-center gap-1">
                              <Badge size="sm" tone="warning">blocker</Badge>
                              <GlossaryTooltip term="not_admitted_blocker" iconSize={12} />
                            </span>
                          )}
                        </div>
                      </div>

                      {policy.reason && (
                        <p className="break-words text-xs leading-5 font-medium text-app-warning">Restriction reason: {policy.reason}</p>
                      )}

                      {inv && (
                        <div className="min-w-0 space-y-2 rounded-button border border-app-border/50 bg-app-surface p-3 text-xs text-app-muted">
                          <p className="break-words font-semibold text-app-text">
                            Inventory Skew <span className="font-normal text-app-muted">(scope: {inv.scope ?? 'unknown'})</span>
                          </p>
                          <dl className="grid min-w-0 grid-cols-2 gap-x-4 gap-y-2">
                            <div className="min-w-0">
                              <dt className="text-2xs text-app-muted">Base cash</dt>
                              <dd className="break-all font-mono font-semibold tabular-nums text-app-text">{inv.base_cash ?? '—'}</dd>
                            </div>
                            <div className="min-w-0">
                              <dt className="text-2xs text-app-muted">Cash quote</dt>
                              <dd className="break-all font-mono font-semibold tabular-nums text-app-text">{inv.cash_quote ? formatUsdt(inv.cash_quote) : '—'}</dd>
                            </div>
                            <div className="min-w-0">
                              <dt className="text-2xs text-app-muted">Buy multiplier</dt>
                              <dd className="font-mono font-semibold tabular-nums text-app-text">{inv.buy_multiplier ?? '—'}x</dd>
                            </div>
                            <div className="min-w-0">
                              <dt className="text-2xs text-app-muted">Sell multiplier</dt>
                              <dd className="font-mono font-semibold tabular-nums text-app-text">{inv.sell_multiplier ?? '—'}x</dd>
                            </div>
                            {inv.valuation_price && (
                              <div className="col-span-2 min-w-0">
                                <dt className="text-2xs text-app-muted">Valuation price</dt>
                                <dd className="break-all font-mono font-semibold tabular-nums text-app-text">{inv.valuation_price}</dd>
                              </div>
                            )}
                          </dl>
                          {inv.reason_code && <p className="break-words font-medium text-app-warning">Inventory blocker: {inv.reason_code}</p>}
                        </div>
                      )}

                      {guard && (
                        <div className="break-words text-xs leading-5 text-app-muted">
                          <span className="font-semibold text-app-text">Quote Guard: </span>
                          {policy.observation === 'fresh' && guard.ready ? 'ready' : 'unverified'} · Deviation {guard.deviation_bps !== null && guard.deviation_bps !== undefined ? formatSpread(guard.deviation_bps) : '—'} · {guard.mode ?? 'unknown'}
                          {guard.reason_code && <span className="text-app-warning"> · Blocker: {guard.reason_code}</span>}
                        </div>
                      )}

                      {(buyEvidence?.diagnosis || sellEvidence?.diagnosis) && (
                        <div className="break-words rounded-button bg-app-action/5 px-3 py-2 text-xs leading-5 text-app-muted">
                          <span className="font-semibold text-app-action">Recommended action: </span>
                          {buyEvidence?.diagnosis?.next_action && (
                            <span>Buy: {formatDiagnosisAction(buyEvidence.diagnosis.next_action)}. </span>
                          )}
                          {sellEvidence?.diagnosis?.next_action && (
                            <span>Sell: {formatDiagnosisAction(sellEvidence.diagnosis.next_action)}.</span>
                          )}
                        </div>
                      )}
                    </div>
                  )
                })}
              </div>
            </details>
          )}
        </div>
      )}
    </div>
  )
}
