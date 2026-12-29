import { useEffect, useRef, useState } from 'react'
import { Link } from '@tanstack/react-router'
import { AlertTriangle, ArrowUpRight, Info } from 'lucide-react'
import { Badge } from '../../shared/components/Badge'
import { GlossaryTooltip } from '../../shared/components/GlossaryTooltip'
import { Surface } from '../../shared/components/Surface'
import { cn } from '../../shared/utils/cn'
import { formatUtcDateTime } from '../../shared/utils/dateTime'
import { formatAmount, formatAssetAmount } from '../../shared/utils/formatters'
import { BackendGapChip } from './BackendGapChip'
import { formatRiskValueForDisplay, formatUsdtForDisplay } from './formatNumbers'
import type { DetailMode } from './LiquidityVerdictCard'
import type { OverviewModel } from './model'
import { parseAmount } from './parseAmount'
import type { CapitalRiskView, MandateLimitRow } from './supplement'
import { AllocationBar, type AllocationSegment } from './visuals/AllocationBar'

// Position prices are raw decimal strings. Preserve exponents and reject partial numbers.
function positionPrice(value: string | null | undefined) {
  const price = Number(value)
  return Number.isFinite(price) && price > 0 ? price : null
}

const priceFormat = new Intl.NumberFormat('en-US', { maximumSignificantDigits: 5 })

function formatMarketPrefix(market?: string | null): string | null {
  if (!market) return null
  const normalized = market.toLowerCase()
  if (normalized === 'spot') return 'Spot'
  if (normalized === 'perpetual' || normalized === 'perp') return 'Perp'
  return market.charAt(0).toUpperCase() + market.slice(1)
}

function formatRuleFullLabel(limit: Pick<MandateLimitRow, 'ruleId' | 'market' | 'controllerId'>): string {
  const marketPrefix = formatMarketPrefix(limit.market)
  switch (limit.ruleId) {
    case 'drawdown_global':
      return 'Global Drawdown'
    case 'drawdown_controller':
      return marketPrefix
        ? `${marketPrefix} Controller Drawdown`
        : limit.controllerId
          ? `Controller Drawdown (${limit.controllerId})`
          : 'Controller Drawdown'
    case 'spot_outflow':
      return 'Spot Outflow'
    case 'quote_deviation':
      return marketPrefix ? `${marketPrefix} Quote Deviation` : 'Quote Deviation'
    case 'inventory_base':
      return marketPrefix ? `${marketPrefix} Base Inventory` : 'Base Inventory'
    case 'inventory_long':
      return marketPrefix ? `${marketPrefix} Long Position Limit` : 'Long Position Limit'
    case 'inventory_short':
      return marketPrefix ? `${marketPrefix} Short Position Limit` : 'Short Position Limit'
    case 'inventory_gross':
      return marketPrefix ? `${marketPrefix} Gross Position Limit` : 'Gross Position Limit'
    default: {
      const readable = limit.ruleId
        .split('_')
        .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
        .join(' ')
      return marketPrefix && !readable.toLowerCase().startsWith(marketPrefix.toLowerCase())
        ? `${marketPrefix} ${readable}`
        : readable
    }
  }
}

function formatRuleTileLabel(limit: Pick<MandateLimitRow, 'ruleId' | 'market' | 'controllerId'>): string {
  const marketPrefix = formatMarketPrefix(limit.market)
  switch (limit.ruleId) {
    case 'drawdown_global':
      return 'Global Drawdown'
    case 'drawdown_controller':
      return marketPrefix
        ? `${marketPrefix} Drawdown`
        : limit.controllerId
          ? `Drawdown · ${limit.controllerId}`
          : 'Controller Drawdown'
    case 'spot_outflow':
      return 'Spot Outflow'
    case 'quote_deviation':
      return marketPrefix ? `${marketPrefix} Quote Dev` : 'Quote Deviation'
    case 'inventory_base':
      return marketPrefix ? `${marketPrefix} Inventory` : 'Base Inventory'
    case 'inventory_long':
      return marketPrefix ? `${marketPrefix} Long Cap` : 'Long Cap'
    case 'inventory_short':
      return marketPrefix ? `${marketPrefix} Short Cap` : 'Short Cap'
    case 'inventory_gross':
      return marketPrefix ? `${marketPrefix} Gross Cap` : 'Gross Cap'
    default:
      return formatRuleFullLabel(limit)
  }
}

function resolveVenueLabel(source?: string | null, connector?: string | null): string {
  if (source?.startsWith('okx')) return 'OKX'
  if (connector) return connector.toUpperCase()
  if (source) {
    const prefix = source.split('_')[0]
    if (prefix && prefix !== 'account' && prefix !== 'balance') {
      return prefix.toUpperCase()
    }
  }
  return 'Exchange'
}

const ALLOCATION_COLORS = ['bg-app-action', 'bg-app-success', 'bg-app-accent', 'bg-app-warning']

function buildAllocationSegments(
  view: CapitalRiskView,
  accounts?: OverviewModel['accounts'],
): { caption: string; segments: AllocationSegment[] } | null {
  if (view.portfolio.available) {
    const p = view.portfolio.value
    const stale = view.portfolio.stale
    if (p.assets && p.assets.length > 0) {
      const items = p.assets
        .map((asset, index) => {
          const val = parseAmount(asset.value_usdt) ?? 0
          return {
            key: asset.asset,
            fraction: val,
            label: `${asset.asset} · ${formatUsdtForDisplay(asset.value_usdt) ?? asset.value_usdt} USDT`,
            colorClass: ALLOCATION_COLORS[index % ALLOCATION_COLORS.length],
            hatched: stale,
          }
        })
        .filter((seg) => seg.fraction > 0)
      if (items.length > 0) {
        return { caption: stale ? 'Asset mix (stale valuation)' : 'Asset mix (USDT valuation)', segments: items }
      }
    }
    const raw = [
      { key: 'usdt', label: 'USDT', val: parseAmount(p.usdt) ?? 0, colorClass: 'bg-app-action' },
      { key: 'life', label: 'LIFE', val: parseAmount(p.life_usdt) ?? 0, colorClass: 'bg-app-success' },
      { key: 'other', label: 'Other', val: parseAmount(p.other_assets_usdt) ?? 0, colorClass: 'bg-app-accent' },
    ].filter((seg) => seg.val > 0)
    if (raw.length > 0) {
      return {
        caption: stale ? 'Asset mix (stale valuation)' : 'Asset mix (USDT valuation)',
        segments: raw.map((seg) => ({
          key: seg.key,
          fraction: seg.val,
          label: `${seg.label} · ${formatAmount(seg.val, 0)}`,
          colorClass: seg.colorClass,
          hatched: stale,
        })),
      }
    }
  }

  // Honest fallback: USDT available vs reserved/margin from verified account balance (no cross-asset price invention)
  const usdt = accounts
    ?.flatMap((a) => a.balances)
    .find((b) => b.currency.toUpperCase() === 'USDT' && b.observation === 'fresh')
  if (usdt) {
    const total = parseAmount(usdt.equity ?? usdt.cash_balance) ?? 0
    const avail = parseAmount(usdt.available_equity ?? usdt.available_cash) ?? 0
    if (total > 0) {
      const clampedAvail = Math.min(total, Math.max(0, avail))
      const locked = Math.max(0, total - clampedAvail)
      const segments: AllocationSegment[] = []
      if (clampedAvail > 0) {
        segments.push({
          key: 'usdt-avail',
          fraction: clampedAvail,
          label: `USDT available · ${formatAmount(clampedAvail, 0)}`,
          colorClass: 'bg-app-action',
        })
      }
      if (locked > 0) {
        segments.push({
          key: 'usdt-locked',
          fraction: locked,
          label: `Margin / reserved · ${formatAmount(locked, 0)}`,
          colorClass: 'bg-app-warning',
          hatched: true,
        })
      }
      if (segments.length > 0) {
        return { caption: 'USDT balance split', segments }
      }
    }
  }

  return null
}

interface RiskIntensityStyle {
  level: 'unknown' | 'l0' | 'l1' | 'l2' | 'l3' | 'l4' | 'l5'
  tile: string
  card: string
  badge: string
  bar: string
  value: string
}

/**
 * Progressive 6-step risk heatmap intensity (0% idle → low → moderate → elevated → high → critical/breached).
 * Colors deepen smoothly as utilization climbs while preserving legible contrast in both light and dark themes.
 */
function riskIntensity(ratio: number | null, status: MandateLimitRow['status']): RiskIntensityStyle {
  if (status === 'violated' || (status !== 'unknown' && ratio !== null && ratio >= 0.95)) {
    return {
      level: 'l5',
      tile: 'border-app-danger bg-app-danger/35 text-app-text ring-1 ring-app-danger/30',
      card: 'border-app-danger/70 bg-app-danger/20',
      badge: 'bg-app-danger/30 text-app-danger',
      bar: 'bg-app-danger',
      value: 'text-app-danger',
    }
  }
  if (status === 'unknown' || ratio === null) {
    return {
      level: 'unknown',
      tile: 'border-dashed border-app-border bg-transparent text-app-muted',
      card: 'border-dashed border-app-border/60 bg-app-surface/40',
      badge: 'bg-app-surface-muted text-app-muted',
      bar: 'bg-app-border',
      value: 'text-app-muted',
    }
  }
  if (ratio >= 0.85) {
    return {
      level: 'l4',
      tile: 'border-app-warning/85 bg-app-warning/35 text-app-text',
      card: 'border-app-warning/70 bg-app-warning/20',
      badge: 'bg-app-warning/30 text-app-text',
      bar: 'bg-app-warning',
      value: 'text-app-warning',
    }
  }
  if (ratio >= 0.7) {
    return {
      level: 'l3',
      tile: 'border-app-warning/45 bg-app-warning/15 text-app-text',
      card: 'border-app-warning/40 bg-app-warning/10',
      badge: 'bg-app-warning/20 text-app-warning',
      bar: 'bg-app-warning/75',
      value: 'text-app-warning',
    }
  }
  if (ratio >= 0.35) {
    return {
      level: 'l2',
      tile: 'border-app-success/55 bg-app-success/25 text-app-text',
      card: 'border-app-success/45 bg-app-success/15',
      badge: 'bg-app-success/25 text-app-success',
      bar: 'bg-app-success',
      value: 'text-app-text',
    }
  }
  if (ratio > 0) {
    return {
      level: 'l1',
      tile: 'border-app-success/25 bg-app-success/10 text-app-text',
      card: 'border-app-success/25 bg-app-success/5',
      badge: 'bg-app-success/15 text-app-success',
      bar: 'bg-app-success/65',
      value: 'text-app-text',
    }
  }
  return {
    level: 'l0',
    tile: 'border-app-border/70 bg-app-surface-muted/40 text-app-muted',
    card: 'border-app-border/40 bg-app-surface/50',
    badge: 'bg-app-surface-muted text-app-muted',
    bar: 'bg-app-success/40',
    value: 'text-app-muted',
  }
}

function riskRuleKey(limit: Pick<MandateLimitRow, 'ruleId' | 'market' | 'controllerId'>): string {
  return `${limit.ruleId}::${limit.market ?? limit.controllerId ?? 'global'}`
}

function isInactiveMarketRule(
  limit: Pick<MandateLimitRow, 'market' | 'status'>,
  activeMarketMode?: 'spot' | 'perpetual' | 'both',
): boolean {
  if (limit.status === 'violated' || !activeMarketMode || activeMarketMode === 'both' || !limit.market) return false
  const normalized = limit.market.toLowerCase()
  if (activeMarketMode === 'spot') return normalized === 'perpetual' || normalized === 'perp'
  if (activeMarketMode === 'perpetual') return normalized === 'spot'
  return false
}

/** Danh sách rule limit → current — dùng trong dialog Capital Protection (nguồn duy nhất sau khi gộp nút). */
export function RiskLimitsList({
  limits,
  focusedRuleKey,
  activeMarketMode,
}: {
  limits: MandateLimitRow[]
  focusedRuleKey?: string | null
  activeMarketMode?: 'spot' | 'perpetual' | 'both'
}) {
  const containerRef = useRef<HTMLDivElement>(null)
  const [highlightedKey, setHighlightedKey] = useState<string | null>(null)

  useEffect(() => {
    if (!focusedRuleKey) return
    setHighlightedKey(focusedRuleKey)
    const escaped = typeof CSS !== 'undefined' && typeof CSS.escape === 'function' ? CSS.escape(focusedRuleKey) : focusedRuleKey.replaceAll('"', '\\"')
    const target = containerRef.current?.querySelector<HTMLElement>(`[data-rule-key="${escaped}"]`)
    target?.scrollIntoView?.({ behavior: 'smooth', block: 'center' })
    const timer = window.setTimeout(() => setHighlightedKey(null), 1800)
    return () => window.clearTimeout(timer)
  }, [focusedRuleKey])

  if (limits.length === 0) return <p className="text-xs text-app-muted">No risk rules data</p>
  const orderedLimits = [...limits].sort((a, b) => {
    const aInactive = isInactiveMarketRule(a, activeMarketMode) ? 1 : 0
    const bInactive = isInactiveMarketRule(b, activeMarketMode) ? 1 : 0
    return aInactive - bInactive
  })
  return (
    <div ref={containerRef} className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
      {orderedLimits.map((limit, idx) => {
        if (limit.status === 'disabled') {
          return (
            <div key={`${riskRuleKey(limit)}-${idx}`} className="flex items-center justify-between rounded-card border border-app-border p-3 text-xs">
              <span className="font-semibold text-app-text">{formatRuleFullLabel(limit)}</span>
              <span className="text-app-muted">Disabled</span>
            </div>
          )
        }
        const curNum = parseAmount(limit.current)
        const limNum = parseAmount(limit.limit)
        const hasRatio = curNum !== null && limNum !== null && limNum > 0
        const ratio = hasRatio ? Math.min(1, Math.max(0, curNum / limNum)) : null
        const pct = ratio !== null ? (ratio * 100).toFixed(1) : null
        const intensity = riskIntensity(ratio, limit.status)
        const fullLabel = formatRuleFullLabel(limit)
        const ruleKey = riskRuleKey(limit)
        const isHighlighted = highlightedKey === ruleKey
        const inactive = isInactiveMarketRule(limit, activeMarketMode)

        return (
          <div
            key={`${ruleKey}-${idx}`}
            data-rule-key={ruleKey}
            data-risk-level={intensity.level}
            title={`${fullLabel} (${limit.ruleId}${limit.market ? ` · ${limit.market}` : ''})`}
            className={cn(
              'rounded-card border p-3 transition-colors duration-200',
              inactive ? 'border-dashed border-app-border/70 bg-app-surface-muted/30 opacity-85' : intensity.card,
              isHighlighted && 'ring-2 ring-app-action ring-offset-1 ring-offset-app-surface',
            )}
          >
            <div className="flex items-start justify-between gap-2">
              <div className="min-w-0 space-y-0.5">
                <p className="break-words text-xs font-semibold leading-snug text-app-text">
                  {fullLabel}
                </p>
                {limit.status === 'violated' && <p className="text-2xs font-semibold text-app-danger">Violated</p>}
                {inactive && (
                  <p className="text-2xs text-app-muted">
                    Inactive market ({activeMarketMode === 'spot' ? 'Spot-only' : 'Perp-only'} session)
                  </p>
                )}
              </div>
              <div className="shrink-0 text-right">
                {pct !== null ? (
                  <span className={cn('inline-block rounded-pill px-2 py-0.5 font-mono text-2xs font-bold tabular-nums', inactive ? 'bg-app-surface-muted text-app-muted' : intensity.badge)}>
                    {pct}%
                  </span>
                ) : (
                  <span className="font-mono text-2xs text-app-muted">—</span>
                )}
              </div>
            </div>

            <div className="mt-2 flex items-baseline justify-between gap-2 font-mono text-xs tabular-nums">
              <span className={cn('font-bold', inactive ? 'text-app-muted' : intensity.value)}>
                {formatRiskValueForDisplay(limit.current, limit.unit)}
              </span>
              <span className="text-2xs text-app-muted">
                / {formatRiskValueForDisplay(limit.limit, limit.unit)} {limit.unit}
              </span>
            </div>

            {/* Mini Progress Bar */}
            <div className="mt-2 h-1.5 w-full overflow-hidden rounded-pill bg-app-border/30">
              <div
                className={cn('h-full rounded-pill transition-[width] duration-300', ratio !== null ? (inactive ? 'bg-app-muted/50' : intensity.bar) : 'bg-transparent')}
                style={{ width: ratio !== null ? `${Math.max(2, ratio * 100)}%` : '0%' }}
              />
            </div>
          </div>
        )
      })}
    </div>
  )
}

/**
 * Zone 3 — Visual Capital, Inventory & Risk 3-Column Bento.
 * Card 1: Trading balances (USD equity + session delta + Asset Allocation Bar + fees)
 * Card 2: Positions & inventory (Bipolar Inventory Skew Gauge + Liquidation Safety Buffer)
 * Card 3: Risk limits (Compact Risk Matrix + Top-3 closest-to-limit threshold bars)
 */
export function CapitalRiskCard({
  view,
  mode,
  accounts,
  riskLimits = [],
  activeMarketMode,
  onOpenRiskGuards,
  onViewBalances,
}: {
  view: CapitalRiskView
  mode: DetailMode
  accounts?: OverviewModel['accounts']
  riskLimits?: MandateLimitRow[]
  activeMarketMode?: 'spot' | 'perpetual' | 'both'
  onOpenRiskGuards?: (focusedRuleKey?: string) => void
  onViewBalances?: () => void
}) {
  const c = view
  const accountEquityObs = c.accountEquity
  const accountEquity = accountEquityObs?.available ? accountEquityObs.value : null
  const venueLabel = resolveVenueLabel(accountEquity?.source, accounts?.[0]?.balances[0]?.connector)
  const equityObservedTime = accountEquityObs?.available && accountEquityObs.observedAt
    ? new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(accountEquityObs.observedAt))
    : null
  const allocation = buildAllocationSegments(c, accounts)
  const staleBalances = (accounts ?? [])
    .flatMap((a) => a.balances)
    .filter((b) => b.observation === 'stale' || b.stale || b.present_in_latest_snapshot === false)
  const staleBalanceAssets = Array.from(new Set(staleBalances.map((b) => b.currency.toUpperCase())))
  const hasStalePosition = c.positions.some((p) => p.stale)

  const activeRules = riskLimits.filter((r) => r.status !== 'disabled')
  const scoredRules = activeRules
    .map((limit, index) => {
      const curNum = parseAmount(limit.current)
      const limNum = parseAmount(limit.limit)
      const hasRatio = curNum !== null && limNum !== null && limNum > 0
      const ratio = hasRatio ? Math.min(1, Math.max(0, curNum / limNum)) : null
      const intensity = riskIntensity(ratio, limit.status)
      const inactive = isInactiveMarketRule(limit, activeMarketMode)
      return { limit, index, ratio, intensity, inactive }
    })
    .sort((a, b) => Number(a.inactive) - Number(b.inactive))
  const topClosestRules = [...scoredRules]
    .sort((a, b) => {
      if (a.inactive !== b.inactive) return a.inactive ? 1 : -1
      if ((a.limit.status === 'violated') !== (b.limit.status === 'violated')) return a.limit.status === 'violated' ? -1 : 1
      if ((a.intensity.level === 'l5') !== (b.intensity.level === 'l5')) return a.intensity.level === 'l5' ? -1 : 1
      return (b.ratio ?? -1) - (a.ratio ?? -1)
    })
    .slice(0, 3)

  return (
    <div id="capital-risk-card" className="grid scroll-mt-24 grid-cols-1 gap-4 lg:grid-cols-3">
      {/* Card 1: Trading Balances & Asset Allocation */}
      <Surface className="flex flex-col justify-between space-y-4 p-4 sm:p-5">
        <div className="space-y-3">
          <div className="flex items-center justify-between gap-2">
            <h3 className="text-xs font-bold uppercase tracking-wider text-app-muted">Trading balances</h3>
            {accountEquity && (
              <span
                className="inline-flex cursor-help items-center gap-1 text-2xs text-app-muted"
                title={`${venueLabel} account equity · includes position PnL · Source: ${accountEquity.source}${equityObservedTime ? ` · Updated ${equityObservedTime}` : ''}`}
              >
                <span>{venueLabel}{accountEquityObs?.available && accountEquityObs.stale ? ' · Stale' : ''}</span>
                <Info size={12} aria-hidden="true" />
              </span>
            )}
          </div>

          {accountEquity ? (
            <div className="space-y-1">
              <div className="flex flex-wrap items-baseline gap-2">
                <span className="font-mono text-2xl font-bold tabular-nums text-app-text">
                  {formatAmount(accountEquity.total_usd, 2)} USD
                </span>
                {c.sessionDelta.available && c.sessionDelta.value?.usdt != null && (
                  <span
                    className={cn(
                      'inline-flex items-center rounded-pill px-2 py-0.5 font-mono text-2xs font-bold tabular-nums',
                      (parseAmount(c.sessionDelta.value.usdt) ?? 0) >= 0
                        ? 'bg-app-success/15 text-app-success'
                        : 'bg-app-danger/15 text-app-danger',
                    )}
                    title="Session equity delta"
                  >
                    {(parseAmount(c.sessionDelta.value.usdt) ?? 0) >= 0 ? '+' : ''}
                    {formatUsdtForDisplay(c.sessionDelta.value.usdt)} USDT
                    {c.sessionDelta.value.pct != null && ` (${(parseAmount(c.sessionDelta.value.pct) ?? 0) >= 0 ? '+' : ''}${Number(c.sessionDelta.value.pct).toFixed(2)}%)`}
                  </span>
                )}
              </div>
              <p className="text-2xs text-app-muted">
                {venueLabel} account equity · includes position PnL
                {accountEquityObs?.available && accountEquityObs.stale ? ' · stale' : ''}
              </p>
            </div>
          ) : (
            <div className="space-y-1">
              <span className="font-mono text-2xl font-bold tabular-nums text-app-text">—</span>
              <p className="text-xs text-app-muted">
                {accountEquityObs?.available && accountEquityObs.stale ? 'Account equity is stale' : 'Account equity unavailable'}
              </p>
            </div>
          )}

          {allocation && (
            <AllocationBar
              caption={allocation.caption}
              segments={allocation.segments}
              aria-label={allocation.caption}
            />
          )}

          {staleBalanceAssets.length > 0 && (
            <div
              role="status"
              className="flex items-center justify-between gap-2 rounded-button border border-app-warning/35 bg-app-warning/10 px-2.5 py-1.5 text-2xs text-app-text"
            >
              <span className="inline-flex min-w-0 items-center gap-1.5 truncate">
                <AlertTriangle size={12} className="shrink-0 text-app-warning" aria-hidden="true" />
                <span className="truncate font-medium">Stale balance: <span className="font-mono font-semibold">{staleBalanceAssets.join(', ')}</span></span>
              </span>
              <GlossaryTooltip
                entry={{
                  title: 'Stale / Unverified Balance',
                  summary: `${staleBalanceAssets.join(', ')} was missing from the latest exchange snapshot or has an outdated timestamp. Click "View balances" to inspect observation timestamps before acting.`,
                }}
                iconSize={12}
              />
            </div>
          )}
        </div>

        <div className="space-y-2 border-t border-app-border/50 pt-3 text-xs">
          <div className="flex items-center justify-between gap-2 text-2xs text-app-muted">
            <span className="flex flex-wrap items-center gap-1.5">
              {c.fees.available
                ? `Session fees${c.fees.stale ? ' · stale' : ''}${c.fees.value.processing_state === 'catching_up' ? ' · catching up' : ''}${!c.fees.value.history_complete ? ' · history incomplete' : ''}`
                : 'Session fees'}
              {!c.fees.available && (
                <>
                  <BackendGapChip detail={c.fees.reason ?? 'Aggregate session fees are not yet reported for this session.'} />
                  <GlossaryTooltip
                    entry={{
                      title: 'Session Fees Unavailable',
                      summary: 'Aggregate session fee calculation is either still catching up or not yet reported by the backend for this session. Individual fill fees remain visible on the Orders page.',
                      technicalNote: c.fees.reason ? `Reason: ${c.fees.reason}` : undefined,
                    }}
                  />
                </>
              )}
            </span>
            <span className="font-mono font-bold tabular-nums text-app-text">
              {c.fees.available ? `${formatUsdtForDisplay(c.fees.value.total_usdt) ?? '—'} USDT` : '—'}
            </span>
          </div>

          {onViewBalances && (
            <div className="flex justify-end">
              <button
                type="button"
                onClick={onViewBalances}
                className="rounded-xs text-xs font-semibold text-app-action hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
              >
                View balances →
              </button>
            </div>
          )}
        </div>
      </Surface>

      {/* Card 2: Positions & Inventory (Bipolar Skew + Liquidation Safety Ruler) */}
      <Surface className="flex flex-col justify-between space-y-4 p-4 sm:p-5">
        <div className="space-y-3">
          <div className="flex items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-1.5">
              <h3 className="text-xs font-bold uppercase tracking-wider text-app-muted">Positions &amp; inventory</h3>
              {hasStalePosition && (
                <Badge tone="warning" size="sm">STALE</Badge>
              )}
            </div>
            <Link
              to="/statistics"
              className="inline-flex items-center gap-1 rounded-xs text-2xs font-semibold text-app-action hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
            >
              <span>Controller report</span>
              <ArrowUpRight aria-hidden="true" size={12} />
            </Link>
          </div>

          {c.positions.length === 0 ? (
            c.netPosition.observed ? (
              <div className="space-y-3 py-2">
                <div className="flex items-center justify-between gap-2">
                  <Badge tone="neutral" size="sm" className="font-mono">FLAT</Badge>
                  <span className="font-mono text-xs text-app-muted">0 net perpetual exposure</span>
                </div>
                {/* Centered zero-skew bar */}
                <div className="space-y-1">
                  <div className="relative h-3 w-full overflow-hidden rounded-pill bg-app-surface-muted" role="img" aria-label="Flat inventory position centered at zero">
                    <div className="absolute bottom-0 left-1/2 top-0 w-0.5 -translate-x-1/2 bg-app-text/70" />
                  </div>
                  <div className="flex justify-between font-mono text-2xs text-app-muted">
                    <span>Short cap</span>
                    <span>0</span>
                    <span>Long cap</span>
                  </div>
                </div>
                <p className="text-xs text-app-muted">No perpetual positions — spot only carries inventory, not positions.</p>
              </div>
            ) : (
              <div className="rounded-card border border-dashed border-app-border bg-app-surface-muted/30 p-4 text-center text-xs text-app-muted">
                Net position unavailable — check individual positions
              </div>
            )
          ) : (
            <div className="space-y-4">
              {c.positions.map((p) => {
                const entryNum = positionPrice(p.entry)
                const liqNum = positionPrice(p.liqPrice)
                const markNum = positionPrice(p.markPrice)
                const entryDistPct = entryNum !== null && liqNum !== null
                  ? (Math.abs(entryNum - liqNum) / entryNum) * 100
                  : null
                const signedDistance = !p.stale && markNum !== null && liqNum !== null
                  ? (p.side === 'LONG' ? (markNum - liqNum) / markNum : (liqNum - markNum) / markNum) * 100
                  : null
                const markDistPct = signedDistance !== null && Number.isFinite(signedDistance) ? signedDistance : null
                const markDisplay = markNum === null ? null : priceFormat.format(markNum)
                const entryDisplay = entryNum === null ? null : priceFormat.format(entryNum)
                const liqDisplay = liqNum === null ? null : priceFormat.format(liqNum)
                const pnlDisplay = formatUsdtForDisplay(p.pnlUsdt, true)
                const marginDisplay = formatUsdtForDisplay(p.marginUsdt)
                const amountDisplay = formatAssetAmount(p.amount, p.pair.split('-')[0])
                const limitDisplay = formatAssetAmount(p.inventoryLimit, p.pair.split('-')[0])
                const amountNum = Math.abs(parseAmount(p.amount) ?? 0)
                const limitNum = parseAmount(p.inventoryLimit) ?? 0
                const inventoryPct = limitNum > 0 ? Math.min(100, (amountNum / limitNum) * 100) : null
                const isLong = p.side === 'LONG'
                const skewBarColor = inventoryPct !== null && inventoryPct >= 85
                  ? 'bg-app-warning'
                  : isLong ? 'bg-app-success' : 'bg-app-danger'


                return (
                  <div
                    key={`${p.market}-${p.pair}-${p.side}`}
                    className={cn(
                      'space-y-3 text-xs',
                      p.stale && 'rounded-card border border-app-warning/40 bg-app-warning/5 p-3',
                    )}
                  >
                    {p.stale && (
                      <div
                        role="status"
                        className="flex items-center justify-between gap-2 rounded-button border border-app-warning/35 bg-app-surface px-2.5 py-1.5 text-2xs text-app-text"
                      >
                        <span className="inline-flex min-w-0 items-center gap-1.5 truncate">
                          <AlertTriangle size={12} className="shrink-0 text-app-warning" aria-hidden="true" />
                          <span className="truncate font-semibold text-app-warning">
                            Stale{p.observedAt ? ` · ${formatUtcDateTime(p.observedAt)}` : ''}
                          </span>
                        </span>
                        <GlossaryTooltip
                          entry={{
                            title: 'Stale Position Data — Do Not Act On This',
                            summary: 'Verify the current exposure on the exchange or run Reconciliation before acting on this outdated position observation. Stop session keeps positions open.',
                            technicalNote: p.observedAt ? `Last observed: ${formatUtcDateTime(p.observedAt)}` : undefined,
                          }}
                          iconSize={12}
                        />
                      </div>
                    )}

                    <div className={cn('space-y-3', p.stale && 'opacity-75')}>
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-semibold text-app-text">{p.pair}</span>
                        {p.stale && <Badge tone="warning" size="sm">STALE</Badge>}
                      </div>
                      <Badge tone={p.stale ? 'neutral' : isLong ? 'success' : 'danger'} size="sm" className="font-mono tabular-nums">
                        {p.side} {amountDisplay ?? '—'}
                      </Badge>
                    </div>

                    {/* Bipolar Inventory Skew Gauge (Short Cap <- 0 -> Long Cap) */}
                    <div className="space-y-1">
                      <div className="flex items-baseline justify-between gap-2 text-2xs">
                        <span className="inline-flex items-center gap-1 text-app-muted">
                          Position / side cap
                          <GlossaryTooltip term={isLong ? 'long_cap' : 'short_cap'} />
                        </span>
                        <span className="font-mono font-semibold tabular-nums text-app-text">
                          {amountDisplay ?? '—'} / {limitDisplay ?? '—'}
                          {inventoryPct !== null ? ` (${Math.round(inventoryPct)}%)` : ''}
                        </span>
                      </div>
                      <div
                        className="relative h-3.5 w-full overflow-hidden rounded-pill bg-app-surface-muted"
                        role="img"
                        aria-label={`Inventory skew: ${p.side} ${inventoryPct !== null ? `${Math.round(inventoryPct)}% of cap` : 'cap unavailable'}`}
                      >
                        {/* Warning end zones (>=80%) */}
                        <div className="absolute bottom-0 left-0 top-0 w-[10%] bg-app-warning/15" aria-hidden="true" />
                        <div className="absolute bottom-0 right-0 top-0 w-[10%] bg-app-warning/15" aria-hidden="true" />
                        {inventoryPct !== null && (
                          <div
                            className={cn(
                              'absolute bottom-0.5 top-0.5 transition-[width,left] duration-300',
                              skewBarColor,
                              isLong ? 'rounded-r-pill' : 'rounded-l-pill',
                            )}
                            style={isLong
                              ? { left: '50%', width: `${Math.max(2, inventoryPct / 2)}%` }
                              : { left: `${50 - Math.max(2, inventoryPct / 2)}%`, width: `${Math.max(2, inventoryPct / 2)}%` }}
                          />
                        )}
                        <div className="absolute bottom-0 left-1/2 top-0 w-0.5 -translate-x-1/2 bg-app-text/75" aria-hidden="true" />
                      </div>
                      <div className="flex justify-between font-mono text-2xs text-app-muted">
                        <span className="inline-flex items-center gap-0.5">Short cap <GlossaryTooltip term="short_cap" iconSize={11} /></span>
                        <span>0</span>
                        <span className="inline-flex items-center gap-0.5">Long cap <GlossaryTooltip term="long_cap" iconSize={11} /></span>
                      </div>
                    </div>

                    {/* Liquidation distance from the position snapshot */}
                    <div className="space-y-1.5 rounded-button border border-app-border/60 bg-app-bg p-2.5">
                      <div className="flex items-center justify-between gap-2 text-2xs">
                        <span className="inline-flex items-center gap-1 text-app-muted">
                          {markDistPct !== null ? 'Liquidation distance from mark' : 'Liquidation distance from entry'}
                          <GlossaryTooltip term="liquidation_buffer" />
                        </span>
                        <span className={cn('font-mono font-bold tabular-nums', markDistPct !== null && markDistPct <= 0 ? 'text-app-danger' : 'text-app-text')}>
                          {markDistPct !== null
                            ? `${markDistPct > 0 && markDistPct < 0.01 ? '<0.01' : markDistPct.toFixed(2)}% from mark`
                            : entryDistPct !== null ? `${entryDistPct.toFixed(1)}% from entry` : '—'}
                        </span>
                      </div>
                      {markDistPct !== null && markDistPct <= 0 && (
                        <p className="text-2xs text-app-danger">Mark price is at or beyond the reported liquidation threshold.</p>
                      )}
                      {markDistPct === null && (
                        <p className="text-2xs text-app-muted">
                          {p.stale
                            ? 'Current distance unavailable while position data is stale.'
                            : markDisplay === null
                              ? 'Current distance unavailable without mark price.'
                              : 'Current distance unavailable without a valid liquidation price.'}
                        </p>
                      )}
                      <div className="flex justify-between font-mono text-2xs tabular-nums text-app-muted">
                        <span>Liq {liqDisplay !== null ? `~${liqDisplay}` : '—'}</span>
                        {markDisplay !== null && <span>Mark {markDisplay}</span>}
                        <span>Entry {entryDisplay ?? '—'}</span>
                      </div>
                    </div>

                    {/* Compact PnL & Margin footer */}
                    <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                      <span>
                        <span className="text-app-muted">PnL </span>
                        <span className={cn('font-mono font-bold tabular-nums', (parseAmount(p.pnlUsdt) ?? 0) >= 0 ? 'text-app-success' : 'text-app-danger')}>
                          {pnlDisplay ?? '—'}
                        </span>
                      </span>
                      <span className="font-mono text-2xs tabular-nums text-app-muted">
                        Margin <span className="text-app-text">{marginDisplay ?? '—'}</span>
                      </span>
                    </div>
                    </div>
                  </div>
                )
              })}
            </div>
          )}
        </div>

        <div className="flex items-center justify-between gap-2 border-t border-app-border/50 pt-3 text-2xs text-app-muted">
          <span>
            Net PnL:{' '}
            <strong className={cn('font-mono tabular-nums', (parseAmount(c.netPosition.pnlUsdt) ?? 0) >= 0 ? 'text-app-success' : 'text-app-danger')}>
              {c.netPosition.pnlUsdt !== null ? `${c.netPosition.pnlUsdt} USDT` : '—'}
            </strong>
          </span>
          {hasStalePosition ? (
            <span className="text-right text-app-warning">Omitted while position is stale</span>
          ) : mode === 'operator' && c.positions.length === 0 ? (
            <span>Mark/liq appear with open positions</span>
          ) : null}
        </div>
      </Surface>

      {/* Card 3: Risk Limits Matrix + Top 3 Closest-to-Limit Bars */}
      <Surface className="flex flex-col justify-between space-y-4 p-4 sm:p-5">
        <div className="space-y-3">
          <div className="flex items-center justify-between gap-2">
            <h3 className="text-xs font-bold uppercase tracking-wider text-app-muted">Risk limits</h3>
            <Badge
              tone={c.guardsSummary.status === 'ok' ? 'success' : c.guardsSummary.status === 'attention' ? 'warning' : 'danger'}
              size="sm"
            >
              {c.guardsSummary.status === 'ok' ? 'STABLE' : c.guardsSummary.status === 'attention' ? 'WATCH' : 'INTERVENE'}
            </Badge>
          </div>

          {scoredRules.length > 0 ? (
            <>
              {/* Progressive Heatmap Risk Matrix (full readable labels without clipping) */}
              <ul className="grid grid-cols-1 gap-1.5 sm:grid-cols-2" aria-label="Risk rule utilization matrix">
                {scoredRules.map(({ limit, index, ratio, intensity, inactive }) => {
                  const pctText = ratio !== null ? `${Math.round(ratio * 100)}%` : '—'
                  const fullLabel = formatRuleFullLabel(limit)
                  const tileLabel = formatRuleTileLabel(limit)
                  const titleText = `${fullLabel}${inactive ? ' (Inactive market)' : ''}: ${formatRiskValueForDisplay(limit.current, limit.unit)} / ${formatRiskValueForDisplay(limit.limit, limit.unit)} ${limit.unit}`
                  return (
                    <li key={`${limit.ruleId}-${limit.market ?? limit.controllerId ?? index}`} className="min-w-0">
                      <button
                        type="button"
                        data-risk-level={intensity.level}
                        onClick={() => onOpenRiskGuards?.(riskRuleKey(limit))}
                        disabled={!onOpenRiskGuards}
                        title={titleText}
                        className={cn(
                          'relative flex w-full min-w-0 items-start justify-between gap-1.5 overflow-hidden rounded-button border px-2.5 pb-2 pt-1.5 text-left transition-colors hover:border-app-action/70 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action',
                          inactive ? 'border-dashed border-app-border/70 bg-app-surface-muted/30 text-app-muted' : intensity.tile,
                        )}
                      >
                        <span className="min-w-0 break-words text-2xs font-medium leading-tight">
                          {tileLabel}
                          {limit.status === 'violated' && <span className="block text-2xs font-semibold text-app-danger">Violated</span>}
                          {inactive && <span className="block text-[10px] font-normal text-app-muted">Inactive market</span>}
                        </span>
                        <span className="shrink-0 font-mono text-2xs font-bold tabular-nums">{pctText}</span>
                        {ratio !== null && (
                          <span
                            className="absolute bottom-0 left-0 right-0 h-1 bg-app-border/25"
                            aria-hidden="true"
                          >
                            <span
                              className={cn('block h-full transition-[width] duration-300', inactive ? 'bg-app-muted/50' : intensity.bar)}
                              style={{ width: `${Math.max(ratio > 0 ? 6 : 0, ratio * 100)}%` }}
                            />
                          </span>
                        )}
                      </button>
                    </li>
                  )
                })}
              </ul>

              {/* Compact 6-Step Heatmap Intensity Scale */}
              <div className="flex items-center justify-end gap-1 text-2xs text-app-muted" aria-hidden="true">
                <span>0%</span>
                <span className="h-2 w-3 rounded-[2px] border border-app-border/70 bg-app-surface-muted/40" title="0% Idle" />
                <span className="h-2 w-3 rounded-[2px] border border-app-success/25 bg-app-success/10" title="1–34% Low" />
                <span className="h-2 w-3 rounded-[2px] border border-app-success/55 bg-app-success/25" title="35–69% Moderate" />
                <span className="h-2 w-3 rounded-[2px] border border-app-warning/45 bg-app-warning/15" title="70–84% Elevated" />
                <span className="h-2 w-3 rounded-[2px] border border-app-warning/85 bg-app-warning/35" title="85–94% High" />
                <span className="h-2 w-3 rounded-[2px] border border-app-danger bg-app-danger/35" title="≥95% Critical" />
                <span>100%</span>
              </div>

              {/* Top 3 Closest-to-Limit Bullet Bars */}
              <div className="space-y-2">
                <p className="text-2xs font-semibold text-app-muted">Closest to threshold</p>
                {topClosestRules.map(({ limit, index, ratio, intensity, inactive }) => (
                  <div key={`top-${limit.ruleId}-${index}`} className="space-y-1">
                    <div className="flex items-baseline justify-between gap-2 text-2xs">
                      <span className="break-words font-medium text-app-text">
                        {formatRuleFullLabel(limit)}
                        {limit.status === 'violated' && <span className="ml-1 font-semibold text-app-danger">(violated)</span>}
                        {inactive && <span className="ml-1 font-normal text-app-muted">(inactive)</span>}
                      </span>
                      <span className="shrink-0 font-mono tabular-nums text-app-muted">
                        <strong className={inactive ? 'text-app-muted' : intensity.value}>
                          {formatRiskValueForDisplay(limit.current, limit.unit)}
                        </strong>
                        {' / '}
                        {formatRiskValueForDisplay(limit.limit, limit.unit)}
                      </span>
                    </div>
                    <div className="h-1.5 w-full overflow-hidden rounded-pill bg-app-surface-muted" aria-hidden="true">
                      <div
                        className={cn('h-full rounded-pill transition-[width] duration-300', inactive ? 'bg-app-muted/50' : intensity.bar)}
                        style={{ width: ratio !== null ? `${Math.max(3, ratio * 100)}%` : '0%' }}
                      />
                    </div>
                  </div>
                ))}
              </div>
            </>
          ) : (
            <div className="space-y-2 py-1">
              <p className="text-xs leading-relaxed text-app-text">{c.guardsSummary.headline}</p>
              <p className="text-2xs text-app-muted">
                <span className="font-mono font-semibold text-app-text">
                  {c.guardsSummary.violationCount}/{c.guardsSummary.totalCount}
                </span>{' '}
                limits touched
              </p>
            </div>
          )}
        </div>

        <div className="flex items-center justify-between border-t border-app-border/50 pt-3 text-xs">
          <span className="font-mono text-2xs tabular-nums text-app-muted">
            {c.guardsSummary.violationCount}/{c.guardsSummary.totalCount} breached
          </span>
          {onOpenRiskGuards && (
            <button
              type="button"
              onClick={() => onOpenRiskGuards()}
              className="inline-flex min-h-[28px] items-center gap-1 rounded text-xs font-semibold text-app-action hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
            >
              Rule &amp; policy details <ArrowUpRight size={13} aria-hidden="true" />
            </button>
          )}
        </div>
      </Surface>
    </div>
  )
}
