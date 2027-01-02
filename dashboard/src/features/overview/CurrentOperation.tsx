import { useEffect, useState, type ReactNode } from 'react'
import { Infinity as InfinityIcon, RefreshCw, ShieldAlert, ShieldCheck, ShieldQuestion } from 'lucide-react'
import { Badge } from '../../shared/components/Badge'
import { Banner } from '../../shared/components/Banner'
import { Surface } from '../../shared/components/Surface'
import { cn } from '../../shared/utils/cn'
import { formatAmount, formatPairAmount, pairAssets } from '../../shared/utils/formatters'
import type { ObservationState, OverviewModel } from './model'
import { SessionCountdownRing } from './SessionCountdownRing'
import type { GuardsSummary, MandateView } from './supplement'

const statusLabels: Record<MandateView['operationalStatus'], string> = {
  RUNNING: 'Running',
  STARTING: 'Starting',
  STOPPING: 'Stopping',
  STOPPED: 'Stopped',
  HALTED: 'Halted',
  STALE: 'Last observation is stale',
  UNKNOWN: 'State unverified',
}

function statusToneFor(status: MandateView['operationalStatus']): 'success' | 'danger' | 'warning' | 'neutral' {
  if (status === 'RUNNING') return 'success'
  if (status === 'HALTED') return 'danger'
  if (status === 'STALE' || status === 'STARTING' || status === 'STOPPING') return 'warning'
  return 'neutral'
}

function sideDotColor(fresh: boolean, orderCount: number | null) {
  if (!fresh || orderCount === null) return 'bg-app-muted/50'
  return orderCount > 0 ? 'bg-app-success' : 'bg-app-warning'
}

const LIVE_FRESH_THRESHOLD_SECONDS = 5
const MAX_CLOCK_SKEW_SECONDS = 60

function formatObservedTime(iso: string | null): string | null {
  if (!iso) return null
  const ms = Date.parse(iso)
  return Number.isFinite(ms) ? new Date(ms).toLocaleTimeString('en-GB') : null
}

function formatObservedAge(iso: string | null, nowMs: number): string | null {
  if (!iso) return null
  const ms = Date.parse(iso)
  if (!Number.isFinite(ms)) return null
  const diffSec = Math.floor((nowMs - ms) / 1000)
  // Stay quiet within normal polling cadence and small client/server clock skew;
  // only show elapsed age once data actually starts lagging.
  if (diffSec >= -MAX_CLOCK_SKEW_SECONDS && diffSec < LIVE_FRESH_THRESHOLD_SECONDS) return null
  if (diffSec >= LIVE_FRESH_THRESHOLD_SECONDS && diffSec < 60) return `${diffSec}s ago`
  if (diffSec >= 60 && diffSec < 3600) return `${Math.floor(diffSec / 60)}m ago`
  return new Date(ms).toLocaleTimeString('en-GB')
}

function FreshnessRefreshPill({
  observedAt,
  isFresh,
  isStale,
  refreshing,
  onRefresh,
}: {
  observedAt: string | null
  isFresh: boolean
  isStale: boolean
  refreshing?: boolean
  onRefresh?: () => void
}) {
  const [nowMs, setNowMs] = useState(() => Date.now())
  const [prevObservedAt, setPrevObservedAt] = useState(observedAt)
  if (observedAt !== prevObservedAt) {
    setPrevObservedAt(observedAt)
    setNowMs(Date.now())
  }

  const observedMs = observedAt ? Date.parse(observedAt) : NaN
  const hasObservedAt = Number.isFinite(observedMs)
  const shouldTick = hasObservedAt && Math.abs(nowMs - observedMs) < 3_600_000

  useEffect(() => {
    if (!shouldTick) return
    const id = window.setInterval(() => setNowMs(Date.now()), 1000)
    return () => window.clearInterval(id)
  }, [shouldTick])

  const ageLabel = formatObservedAge(observedAt, nowMs)
  const tone = isFresh ? 'success' : isStale ? 'warning' : 'neutral'
  const prefix = isFresh ? 'Live' : isStale ? 'Stale' : hasObservedAt ? 'Snapshot' : 'Unverified'
  const text = refreshing ? 'Refreshing…' : ageLabel ? `${prefix} · ${ageLabel}` : prefix
  const exactTime = formatObservedTime(observedAt)
  const tooltip = exactTime
    ? `Latest observation at ${exactTime}${onRefresh ? ' · Click to refresh now' : ''}`
    : onRefresh
      ? 'Click to refresh overview data'
      : 'No verified observation timestamp'

  if (onRefresh) {
    return (
      <button
        type="button"
        onClick={onRefresh}
        disabled={refreshing}
        aria-label={`${text} — Refresh overview data`}
        title={tooltip}
        className={cn(
          'inline-flex min-h-[30px] items-center gap-1.5 rounded-pill border px-2.5 py-0.5 font-mono text-2xs font-semibold tabular-nums transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action disabled:opacity-70',
          tone === 'success' && 'border-app-success/30 bg-app-success/10 text-app-success hover:bg-app-success/20',
          tone === 'warning' && 'border-app-warning/35 bg-app-warning/10 text-app-warning hover:bg-app-warning/20',
          tone === 'neutral' && 'border-app-border bg-app-surface-muted text-app-muted hover:text-app-text',
        )}
      >
        <span className="h-1.5 w-1.5 rounded-full bg-current" aria-hidden="true" />
        <span>{text}</span>
        <RefreshCw size={11} className={cn('shrink-0 opacity-80', refreshing && 'animate-spin')} aria-hidden="true" />
      </button>
    )
  }

  return (
    <Badge tone={tone} size="sm" className="gap-1.5 font-mono tabular-nums" title={tooltip}>
      <span className="h-1.5 w-1.5 rounded-full bg-current" aria-hidden="true" />
      {hasObservedAt ? (
        <time dateTime={observedAt ?? undefined}>{text}</time>
      ) : (
        <span>{text}</span>
      )}
    </Badge>
  )
}

/**
 * Unified Command & Mandate Strip (Zone 1).
 * Combines live operational status, countdown ring, assigned profile/market mandate,
 * compact 2-sided quote status pills (opening QuoteDetails), guard summary, and a live freshness/refresh pill.
 * Detailed text alerts only expand when a side is missing or operator guidance is active.
 */
export function CurrentOperation({
  status,
  markets,
  observedAt,
  onQuoteDetails,
  guidance,
  mandate,
  guards,
  statusObservation,
  onOpenProfileExplorer,
  onOpenRiskGuards,
  onRefresh,
  refreshing,
}: {
  status: MandateView['operationalStatus']
  markets: OverviewModel['markets']
  observedAt: string | null
  onQuoteDetails: (market: string) => void
  guidance?: ReactNode
  mandate?: MandateView
  guards?: GuardsSummary
  statusObservation?: ObservationState
  onOpenProfileExplorer?: () => void
  onOpenRiskGuards?: () => void
  onRefresh?: () => void
  refreshing?: boolean
}) {
  const tone = statusToneFor(status)
  const effectiveObservedAt = observedAt ?? mandate?.observedAt ?? null
  const isFresh = statusObservation === 'fresh' && markets.every((m) => m.observation === 'fresh')
  const isStale = status === 'STALE' || statusObservation === 'stale' || markets.some((m) => m.observation === 'session_mismatch')

  const guardLabel = guards
    ? guards.perpetualBuyPaused && guards.violationCount === 1
      ? 'Perp BUY paused · long inventory above limit'
      : guards.status === 'ok'
        ? 'Stable'
        : guards.status === 'attention'
          ? 'Watch'
          : 'Intervention needed'
    : null

  const GuardIcon = !guards ? ShieldQuestion : guards.status === 'ok' ? ShieldCheck : guards.status === 'stop' ? ShieldAlert : ShieldQuestion

  const missingSideAlerts = markets.flatMap((market) => {
    const fresh = market.observation === 'fresh'
    const hasCounts = fresh && market.sides.every((side) => side.orderCount !== null)
    if (!hasCounts) return []
    const label = `${market.market === 'spot' ? 'Spot' : 'Perpetual'}${market.sample.pair ? ` ${market.sample.pair}` : ''}`
    const assets = market.market === 'spot' ? pairAssets(market.sample.pair) : null
    return market.sides
      .filter((side) => side.orderCount === 0)
      .map((side) => ({
        key: `${market.market}-${side.side}`,
        marketLabel: label,
        side: side.side,
        detail: side.activity?.state === 'blocked' || side.activity?.state === 'pending'
          ? side.activity.detail || 'No working orders observed.'
          : 'No working orders observed.',
        sizing: assets && side.activity?.state === 'blocked' && side.diagnosis?.skew_sizing
          ? { ...side.diagnosis.skew_sizing, quote: assets.quote, pair: market.sample.pair }
          : null,
        nextAction: status === 'RUNNING' && !guidance && side.diagnosis?.next_action
          && !side.activity?.detail.includes(side.diagnosis.next_action) ? side.diagnosis.next_action : null,
      }))
  })

  return (
    <Surface className="p-4 sm:p-5" role="region" aria-labelledby="current-operation-heading">
      <h2 id="current-operation-heading" className="sr-only">Current operation</h2>

      <div className="flex flex-wrap items-center justify-between gap-x-5 gap-y-3">
        {/* Left: Countdown + Status + Mandate (Profile · Market · Guards) */}
        <div className="flex min-w-0 flex-wrap items-center gap-3.5">
          {mandate && (
            mandate.durationMode === 'timed' && mandate.timeRemainingSeconds !== null ? (
              <SessionCountdownRing
                remainingSeconds={mandate.timeRemainingSeconds}
                totalSeconds={mandate.totalSessionSeconds}
                observedAt={mandate.observedAt}
                size={48}
              />
            ) : (
              <div
                className="flex h-12 w-12 shrink-0 items-center justify-center rounded-full border border-dashed border-app-border text-app-muted"
                role="img"
                aria-label={mandate.durationMode === 'until_stopped' ? 'Session runs until stopped' : 'Session time remaining unavailable'}
                title={mandate.durationMode === 'until_stopped' ? 'Runs until stopped' : 'No timed countdown'}
              >
                {mandate.durationMode === 'until_stopped'
                  ? <InfinityIcon size={18} aria-hidden="true" />
                  : <span className="font-mono text-xs font-bold">—</span>}
              </div>
            )
          )}

          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <Badge tone={tone} size="sm" className="gap-1.5">
                <span className="h-1.5 w-1.5 rounded-full bg-current" aria-hidden="true" />
                {statusLabels[status]}
              </Badge>

              {mandate && (
                <>
                  {onOpenProfileExplorer && mandate.profileId ? (
                    <button
                      type="button"
                      onClick={onOpenProfileExplorer}
                      className="inline-flex min-h-[28px] items-center gap-1.5 rounded-button border border-app-border/80 bg-app-surface-muted/40 px-2 py-0.5 font-mono text-sm font-bold text-app-text transition-colors hover:border-app-action hover:text-app-action focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
                      title="Click to inspect how this profile prices the traded pair"
                    >
                      <span>{mandate.profileId}</span>
                      <span className="font-sans text-xs font-normal text-app-muted">
                        ({mandate.selection}{mandate.randomStep ? <> · step <span className="font-mono">{mandate.randomStep}</span></> : null})
                      </span>
                      <span className="font-sans text-[10px] font-semibold text-app-action">Details</span>
                    </button>
                  ) : (
                    <span className="font-mono text-sm font-bold text-app-text">
                      {mandate.profileId ?? '—'}
                      <span className="ml-1 font-sans text-xs font-normal text-app-muted">
                        ({mandate.selection}{mandate.randomStep ? <> · step <span className="font-mono">{mandate.randomStep}</span></> : null})
                      </span>
                    </span>
                  )}

                  <span className="rounded bg-app-surface-muted px-2 py-0.5 font-mono text-2xs font-semibold text-app-muted">
                    {mandate.marketMode}
                  </span>
                </>
              )}
            </div>

            {guards && guardLabel && (
              <div className="flex flex-wrap items-center gap-2 text-xs">
                {onOpenRiskGuards ? (
                  <button
                    type="button"
                    onClick={onOpenRiskGuards}
                    className={cn(
                      'inline-flex items-center gap-1.5 rounded font-semibold hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action',
                      guards.status === 'ok' ? 'text-app-success' : guards.status === 'attention' ? 'text-app-warning' : 'text-app-danger',
                    )}
                  >
                    <GuardIcon size={13} aria-hidden="true" />
                    <span>Guards: {guardLabel} ({guards.violationCount}/{guards.totalCount})</span>
                  </button>
                ) : (
                  <span className={cn(
                    'inline-flex items-center gap-1.5 font-semibold',
                    guards.status === 'ok' ? 'text-app-success' : guards.status === 'attention' ? 'text-app-warning' : 'text-app-danger',
                  )}>
                    <GuardIcon size={13} aria-hidden="true" />
                    <span>Guards: {guardLabel} ({guards.violationCount}/{guards.totalCount})</span>
                  </span>
                )}
              </div>
            )}
          </div>
        </div>

        {/* Center: Live 2-Sided Market Status Pills (click to open Quote Details) */}
        <div className="flex flex-wrap items-center gap-2">
          {markets.length === 0 ? (
            <span className="text-xs text-app-muted">No quote observation available.</span>
          ) : (
            markets.map((market) => {
              const fresh = market.observation === 'fresh'
              const buy = market.sides.find((s) => s.side === 'buy')
              const sell = market.sides.find((s) => s.side === 'sell')
              const buyCount = fresh ? buy?.orderCount ?? null : null
              const sellCount = fresh ? sell?.orderCount ?? null : null
              const shortLabel = market.market === 'spot' ? 'Spot' : 'Perp'
              const fullLabel = `${market.market === 'spot' ? 'Spot' : 'Perpetual'}${market.sample.pair ? ` ${market.sample.pair}` : ''}`
              return (
                <button
                  key={market.market}
                  type="button"
                  onClick={() => onQuoteDetails(market.market)}
                  aria-label={`View quote details for ${fullLabel}`}
                  className="inline-flex min-h-[38px] items-center gap-2.5 rounded-card border border-app-border bg-app-bg px-3 py-1.5 text-xs transition-colors hover:border-app-action focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
                  title={`Open quote details for ${fullLabel}`}
                >
                  <span className="font-bold text-app-text">{shortLabel}</span>
                  <span className="inline-flex items-center gap-1" aria-hidden="true">
                    <span className={cn('h-2 w-2 rounded-full', sideDotColor(fresh, buyCount))} />
                    <span className={cn('h-2 w-2 rounded-full', sideDotColor(fresh, sellCount))} />
                  </span>
                  <span className="font-mono tabular-nums text-app-muted">
                    {buyCount !== null && sellCount !== null
                      ? `${buyCount}B · ${sellCount}S`
                      : 'Unverified'}
                  </span>
                  <span className="sr-only">
                    BUY{' '}
                    <span>{buyCount !== null ? `${buyCount} working ${buyCount === 1 ? 'order' : 'orders'}` : 'Unverified'}</span>
                    , SELL{' '}
                    <span>{sellCount !== null ? `${sellCount} working ${sellCount === 1 ? 'order' : 'orders'}` : 'Unverified'}</span>
                  </span>
                </button>
              )
            })
          )}
        </div>

        {/* Right: Live Age & Manual Refresh Pill */}
        <FreshnessRefreshPill
          observedAt={effectiveObservedAt}
          isFresh={isFresh}
          isStale={isStale}
          refreshing={refreshing}
          onRefresh={onRefresh}
        />
      </div>

      {/* Conditional Missing-Side Alert Strip — hidden during healthy two-sided operation */}
      {missingSideAlerts.length > 0 && (
        <Banner variant="warning" size="sm" className="mt-3">
          <ul className="space-y-1.5">
            {missingSideAlerts.map((alert) => (
              <li key={alert.key}>
                <span className="font-bold text-app-text">{alert.marketLabel} {alert.side.toUpperCase()}</span>
                {' · '}
                <span className="text-app-muted">{alert.detail}</span>
                {alert.sizing && (
                  <span className="block break-words tabular-nums text-app-text">
                    After skew · {formatAmount(alert.sizing.budget_quote, 8)} {alert.sizing.quote} side budget
                    {' · '}minimum order {formatAmount(alert.sizing.minimum_quote, 8)} {alert.sizing.quote}
                    {' '}({formatPairAmount(alert.sizing.minimum_base, alert.sizing.pair)})
                  </span>
                )}
                {alert.nextAction ? <span className="font-medium text-app-text"> {alert.nextAction}</span> : null}
              </li>
            ))}
          </ul>
        </Banner>
      )}

      {guidance}
    </Surface>
  )
}
