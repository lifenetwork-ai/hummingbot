import { useState } from 'react'
import { ArrowUpRight, Info, X } from 'lucide-react'
import { Badge } from '../../shared/components/Badge'
import { GlossaryTooltip } from '../../shared/components/GlossaryTooltip'
import { Surface } from '../../shared/components/Surface'
import { cn } from '../../shared/utils/cn'
import { formatAmount, formatDuration, formatPrice, formatSeconds, formatUsdt } from '../../shared/utils/formatters'
import { BackendGapChip } from './BackendGapChip'
import { formatPriceForDisplay, formatUsdtForDisplay } from './formatNumbers'
import type { OverviewModel } from './model'
import { parseAmount } from './parseAmount'
import type { LiquidityMarketView } from './supplement'

export type DetailMode = 'foundation' | 'operator'

type WorkingOrders = OverviewModel['markets'][number]['workingOrders']

interface MinuteSlot {
  index: number
  status: 'eligible' | 'not_eligible' | 'unverified' | 'unobserved'
  tooltip: string
}

function buildMinuteSlots(w: LiquidityMarketView['why'], slotCount = 30): MinuteSlot[] {
  if (w.perMinute && Array.isArray(w.perMinute) && w.perMinute.length > 0) {
    const list = w.perMinute.slice(-slotCount)
    return list.map((m, i) => {
      const minAgo = list.length - i
      let status: MinuteSlot['status'] = 'unobserved'
      let desc = 'No observation'

      if (m.eligible_seconds >= 30) {
        status = 'eligible'
        desc = `Eligible (${formatSeconds(m.eligible_seconds)})`
      } else if (m.restricted_seconds > 0) {
        status = 'not_eligible'
        desc = `Not eligible (${formatSeconds(m.restricted_seconds)} restricted)`
      } else if (m.eligibility_unknown_seconds > 0) {
        status = 'unverified'
        desc = `Unverified (${formatSeconds(m.eligibility_unknown_seconds)} unknown)`
      } else if (m.observed_seconds > 0) {
        status = m.eligible_seconds > 0 ? 'eligible' : 'not_eligible'
        desc = `Observed (${formatSeconds(m.observed_seconds)})`
      }

      return {
        index: i,
        status,
        tooltip: `${minAgo}m ago · ${desc}`,
      }
    })
  }
  return []
}

function CoverageTimeBreakdown({ market, elapsed }: { market: LiquidityMarketView; elapsed: number }) {
  const { why } = market
  const parts = [
    { key: 'eligible', label: 'Eligible', value: why.eligibleSeconds, color: 'bg-app-action' },
    { key: 'restricted', label: 'Restricted', value: why.notEligibleSeconds, color: 'bg-app-warning' },
    { key: 'unverified', label: 'Unverified', value: why.unknownSeconds, color: 'bg-app-border' },
  ].filter((part) => part.value > 0)
  const observed = Math.max(0, parts.reduce((total, part) => total + part.value, 0))
  const unobserved = Math.max(0, elapsed - observed)

  return (
    <div className="mt-2" aria-label="Coverage time breakdown, proportional estimate">
      <div
        className="flex h-3 w-full overflow-hidden rounded-pill border border-dashed border-app-border/70 bg-app-surface-muted"
        role="img"
        aria-label="Proportional coverage time breakdown"
      >
        {parts.map((part) => (
          <span
            key={part.key}
            className={part.color}
            style={{ width: `${Math.min(100, (part.value / elapsed) * 100)}%` }}
            title={`${part.label}: ${formatDuration(part.value)} (${((part.value / elapsed) * 100).toFixed(1)}%)`}
          />
        ))}
        {unobserved > 0 && (
          <span
            className="bg-app-surface-muted/40"
            style={{ width: `${Math.min(100, (unobserved / elapsed) * 100)}%` }}
            title={`Unobserved: ${formatDuration(unobserved)}`}
          />
        )}
      </div>
      <div className="mt-1.5 flex flex-wrap items-center justify-between gap-x-3 gap-y-1 text-2xs text-app-muted">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          {parts.map((part) => (
            <span key={part.key} className="inline-flex items-center gap-1.5">
              <span className={cn('h-2 w-2 rounded-full', part.color)} aria-hidden="true" />
              <span>{part.label}:</span>
              <span className="font-mono tabular-nums font-semibold text-app-text">{formatDuration(part.value)}</span>
              <span className="font-mono tabular-nums text-app-muted/80">({((part.value / elapsed) * 100).toFixed(1)}%)</span>
            </span>
          ))}
          {unobserved > 0 && (
            <span>
              Unobserved: <span className="font-mono tabular-nums text-app-text">{formatDuration(unobserved)}</span>
            </span>
          )}
        </div>
        <span className="italic">Time totals, not a minute-by-minute timeline</span>
      </div>
    </div>
  )
}

function isMet(market: LiquidityMarketView) {
  return (
    market.spreadActualBps !== null && market.spreadTargetBps !== null && market.spreadActualBps <= market.spreadTargetBps &&
    market.coverageTargetFraction !== null && market.fullWindow === true && market.rollingCoverageAvailable && market.measurementReady && market.eligibleSeconds > 0 &&
    (market.coverageFraction ?? 0) >= market.coverageTargetFraction &&
    market.twoSided
  )
}

function resolveReferenceMid(market: LiquidityMarketView): number | null {
  if (market.depth.available && !market.depth.stale) {
    const mid = parseAmount(market.depth.value.reference_mid)
    if (mid !== null && mid > 0) return mid
  }
  const bid = parseAmount(market.bestBid)
  const ask = parseAmount(market.bestAsk)
  if (bid !== null && ask !== null && bid > 0 && ask > bid) return (bid + ask) / 2
  return null
}

function OrderTickStrip({
  market,
  orders,
  hasConfirmedNoBuyOrders,
  bidNum,
  askNum,
}: {
  market: LiquidityMarketView
  orders: WorkingOrders | undefined
  hasConfirmedNoBuyOrders: boolean
  bidNum: number
  askNum: number
}) {
  const [hoveredTip, setHoveredTip] = useState<string | null>(null)
  const [pinnedKey, setPinnedKey] = useState<string | null>(null)
  const mid = resolveReferenceMid(market)
  const activeOrders = orders && orders.length > 0 && mid !== null ? orders : null

  if (activeOrders && mid !== null) {
    const plotted = activeOrders
      .map((order, index) => {
        const price = parseAmount(order.price)
        const notional = parseAmount(order.remaining_notional) ?? 0
        if (price === null || price <= 0) return null
        const offsetBps = ((price - mid) / mid) * 10000
        const key = `${order.side}-${order.price}-${index}`
        const sign = offsetBps > 0 ? '+' : ''
        const priceLabel = formatPriceForDisplay(order.price) ?? formatPrice(order.price)
        const tip = `${order.side} @ ${priceLabel} (${sign}${offsetBps.toFixed(1)} bps) · ${formatUsdt(order.remaining_notional)} · ${order.state === 'OPEN' ? 'Open' : 'Partial'}`
        return { order, index, key, tip, price, notional, offsetBps }
      })
      .filter((item): item is NonNullable<typeof item> => item !== null)

    if (plotted.length > 0) {
      const maxOffset = Math.max(...plotted.map((p) => Math.abs(p.offsetBps)), 1)
      const targetBps = market.spreadTargetBps ?? 25
      const axisHalfBps = Math.max(Math.ceil(targetBps * 1.5), Math.ceil(maxOffset * 1.15), 30)
      const targetHalfPct = Math.min(48, ((targetBps / 2) / axisHalfBps) * 50)
      const maxNotional = Math.max(...plotted.map((p) => p.notional), 1)
      const defaultReadout = `Mid · ${market.buyOrderCount ?? 0} BUY (${market.bidNotional ? formatUsdt(market.bidNotional) : '—'}) · ${market.sellOrderCount ?? 0} SELL (${market.askNotional ? formatUsdt(market.askNotional) : '—'})`
      const pinnedItem = plotted.find((item) => item.key === pinnedKey) ?? null
      const activeReadout = hoveredTip ?? pinnedItem?.tip ?? defaultReadout

      return (
        <div className="mt-2.5">
          <div
            className="relative h-10 w-full overflow-hidden rounded-button border border-app-border/70 bg-app-surface"
            role="group"
            aria-label={`Working order positions around mid price for ${market.pair ?? market.market}: ${market.buyOrderCount ?? 0} BUY, ${market.sellOrderCount ?? 0} SELL`}
          >
            {/* Planned spread zone around mid */}
            {market.spreadTargetBps !== null && (
              <div
                className="absolute bottom-0 top-0 bg-app-action/10"
                style={{ left: `${50 - targetHalfPct}%`, width: `${targetHalfPct * 2}%` }}
                title={`Planned spread zone (±${formatAmount(market.spreadTargetBps / 2, 1)} bps)`}
              />
            )}
            {/* Mid hairline */}
            <div className="absolute bottom-0 left-1/2 top-0 w-px bg-app-muted/50" aria-hidden="true" />
            {/* Individual working order ticks */}
            {plotted.map(({ order, key, tip, notional, offsetBps }) => {
              const clamped = Math.max(-axisHalfBps, Math.min(axisHalfBps, offsetBps))
              const leftPct = 50 + (clamped / axisHalfBps) * 47
              const heightPct = 36 + (notional / maxNotional) * 56
              const isBuy = order.side === 'BUY'
              const isPinned = pinnedKey === key
              return (
                <button
                  key={key}
                  type="button"
                  aria-pressed={isPinned}
                  onClick={() => setPinnedKey((prev) => (prev === key ? null : key))}
                  onMouseEnter={() => setHoveredTip(tip)}
                  onMouseLeave={() => setHoveredTip(null)}
                  onFocus={() => setHoveredTip(tip)}
                  onBlur={() => setHoveredTip(null)}
                  aria-label={tip}
                  title={`${tip} · Click to ${isPinned ? 'unpin' : 'pin'}`}
                  className={cn(
                    'absolute bottom-1 w-2 -translate-x-1/2 rounded-t-sm transition-transform hover:scale-y-110 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action',
                    isBuy ? 'bg-app-success' : 'bg-app-danger',
                    isPinned && 'z-10 scale-y-110 ring-2 ring-app-text ring-offset-1 ring-offset-app-surface',
                  )}
                  style={{ left: `${leftPct}%`, height: `${heightPct}%` }}
                />
              )
            })}
          </div>
          <div className="mt-1 flex items-center justify-between gap-2 text-2xs text-app-muted">
            <span className="shrink-0 font-mono tabular-nums">-{axisHalfBps} bps</span>
            <span className="inline-flex min-w-0 items-center gap-1 font-mono tabular-nums text-app-text">
              <span className="truncate">{activeReadout}</span>
              {pinnedItem && !hoveredTip && (
                <button
                  type="button"
                  onClick={() => setPinnedKey(null)}
                  aria-label="Unpin order detail"
                  className="shrink-0 rounded p-0.5 text-app-muted hover:bg-app-surface-muted hover:text-app-text"
                >
                  <X size={11} aria-hidden="true" />
                </button>
              )}
            </span>
            <span className="shrink-0 font-mono tabular-nums">+{axisHalfBps} bps</span>
          </div>
        </div>
      )
    }
  }

  // Fallback mirrored notional proportion bar when individual working orders are not provided
  const maxNotional = Math.max(bidNum, askNum, 1)
  return (
    <div className="mt-2.5">
      <div
        className="relative flex h-7 w-full items-stretch rounded-button bg-app-surface-muted/60"
        role="img"
        aria-label={`Ladder ${market.pair ?? market.market}: bid ${market.bestBid ?? '—'}, ask ${market.bestAsk ?? '—'}`}
      >
        <div className="flex w-1/2 justify-end">
          {!hasConfirmedNoBuyOrders && bidNum > 0 && (
            <div
              className="h-full rounded-l-button bg-gradient-to-l from-app-success to-app-success/75"
              style={{ width: `${Math.min(100, (bidNum / maxNotional) * 100)}%` }}
              title={`Bid: ${market.buyOrderCount ?? '—'} orders · ${market.bidNotional ? formatUsdt(market.bidNotional) : '—'}`}
            />
          )}
        </div>
        <div className="absolute bottom-0 left-1/2 top-0 flex -translate-x-1/2 items-center justify-center" aria-hidden="true">
          <div className="h-full w-0.5 bg-app-text/60" />
        </div>
        <div className="flex w-1/2 justify-start">
          {askNum > 0 && (
            <div
              className="h-full rounded-r-button bg-gradient-to-r from-app-danger to-app-danger/75"
              style={{ width: `${Math.min(100, (askNum / maxNotional) * 100)}%` }}
              title={`Ask: ${market.sellOrderCount ?? '—'} orders · ${market.askNotional ? formatUsdt(market.askNotional) : '—'}`}
            />
          )}
        </div>
      </div>
      <div className="mt-1 flex items-center justify-between gap-2 text-2xs text-app-muted">
        <span>
          <span className="font-mono tabular-nums text-app-text">{market.buyOrderCount ?? '—'}</span> orders ·{' '}
          <span className="font-mono tabular-nums text-app-text">{market.bidNotional ? formatUsdt(market.bidNotional) : '—'}</span>
        </span>
        <span>
          <span className="font-mono tabular-nums text-app-text">{market.sellOrderCount ?? '—'}</span> orders ·{' '}
          <span className="font-mono tabular-nums text-app-text">{market.askNotional ? formatUsdt(market.askNotional) : '—'}</span>
        </span>
      </div>
    </div>
  )
}

function MarketVerdict({
  market,
  mode,
  orders,
  onQuoteDetails,
  perpetualBuyPaused,
}: {
  market: LiquidityMarketView
  mode: DetailMode
  orders?: WorkingOrders
  onQuoteDetails?: (market: string) => void
  perpetualBuyPaused?: boolean
}) {
  const w = market.why
  const hasIssueDiagnosis = Boolean(w.diagnosis || (w.quotingAbsentSeconds ?? 0) > 20)
  const [showSlaHelp, setShowSlaHelp] = useState(false)
  const [hoveredMinute, setHoveredMinute] = useState<string | null>(null)
  const [pinnedMinuteIdx, setPinnedMinuteIdx] = useState<number | null>(null)

  const spreadMet = market.spreadTargetBps !== null && market.spreadActualBps !== null && market.spreadActualBps <= market.spreadTargetBps
  const ownSpread = market.spreadActualBps === null ? '—' : `${formatAmount(market.spreadActualBps, 2)} bps`
  const plannedSpread = market.spreadTargetBps === null ? '—' : `${formatAmount(market.spreadTargetBps, 2)} bps`
  const overallMet = isMet(market)

  const { buyOrderCount, sellOrderCount } = market
  const hasConfirmedNoBuyOrders = buyOrderCount === 0
  const orderCountsObserved = buyOrderCount !== null && sellOrderCount !== null
  const hasConfirmedOneSidedOrders = orderCountsObserved && (
    (buyOrderCount === 0 && sellOrderCount > 0)
    || (sellOrderCount === 0 && buyOrderCount > 0)
  )
  const hasConfirmedNoActiveQuotes = buyOrderCount === 0 && sellOrderCount === 0
  const hasConfirmedTwoSidedQuotes = orderCountsObserved && buyOrderCount > 0 && sellOrderCount > 0

  const bidNum = hasConfirmedNoBuyOrders ? 0 : parseAmount(market.bidNotional) ?? 0
  const askNum = parseAmount(market.askNotional) ?? 0

  // Spread Bullet Bar geometry
  const targetBps = market.spreadTargetBps
  const actualBps = market.spreadActualBps
  const spreadScale = Math.max((targetBps ?? 25) * 1.6, (actualBps ?? 0) * 1.15, 1)
  const targetMarkerPct = targetBps !== null ? Math.min(96, (targetBps / spreadScale) * 100) : null
  const actualBarPct = actualBps !== null ? Math.min(100, (actualBps / spreadScale) * 100) : 0

  // Depth Butterfly rows (incremental deltas)
  // Prefer deriving bands from fresh 2s working_orders when available so Order Strip and Depth Ladder stay 100% in sync.
  const referenceMid = resolveReferenceMid(market)
  const depthLevels = market.depth.available && referenceMid !== null ? market.depth.value.levels : null
  const useLiveOrderDepth = Boolean(depthLevels && Array.isArray(orders) && referenceMid !== null && referenceMid > 0)
  const depthRows = depthLevels
    ? depthLevels.map((level, i) => {
      const prevLevel = i > 0 ? depthLevels[i - 1] : null
      const prevOffset = prevLevel ? prevLevel.offset_bps : 0
      const bandLabel = i === 0 ? `0–${level.offset_bps} bps` : `${prevOffset}–${level.offset_bps} bps`

      let deltaBid = 0
      let deltaAsk = 0

      if (useLiveOrderDepth && orders && referenceMid) {
        for (const order of orders) {
          const price = parseAmount(order.price)
          const notional = parseAmount(order.remaining_notional) ?? 0
          if (price === null || price <= 0 || notional <= 0) continue
          const distBps = Math.abs(((price - referenceMid) / referenceMid) * 10000)
          const inBand = i === 0
            ? distBps <= level.offset_bps
            : distBps > prevOffset && distBps <= level.offset_bps
          if (!inBand) continue
          if (order.side === 'BUY' && !hasConfirmedNoBuyOrders) deltaBid += notional
          else if (order.side === 'SELL') deltaAsk += notional
        }
      } else {
        const cumBid = hasConfirmedNoBuyOrders ? 0 : parseAmount(level.bid_usdt) ?? 0
        const cumAsk = parseAmount(level.ask_usdt) ?? 0
        const prevBid = prevLevel && !hasConfirmedNoBuyOrders ? parseAmount(prevLevel.bid_usdt) ?? 0 : 0
        const prevAsk = prevLevel ? parseAmount(prevLevel.ask_usdt) ?? 0 : 0

        const rawDeltaBid = cumBid - prevBid
        const rawDeltaAsk = cumAsk - prevAsk
        deltaBid = Math.abs(rawDeltaBid) < 1e-6 ? 0 : Math.max(0, rawDeltaBid)
        deltaAsk = Math.abs(rawDeltaAsk) < 1e-6 ? 0 : Math.max(0, rawDeltaAsk)
      }

      return {
        offsetBps: level.offset_bps,
        bandLabel,
        deltaBid,
        deltaAsk,
        deltaBidStr: formatUsdtForDisplay(deltaBid.toString()) ?? '0.00',
        deltaAskStr: formatUsdtForDisplay(deltaAsk.toString()) ?? '0.00',
      }
    })
    : null
  const maxDepthDelta = depthRows ? Math.max(...depthRows.flatMap((r) => [r.deltaBid, r.deltaAsk]), 1) : 1

  // Inline 30m Coverage Verdict & Barcode
  const elapsed = Math.max(w.elapsedSeconds, 1)
  const minuteSlots = buildMinuteSlots(w)
  const collecting = market.rollingCoverageAvailable && market.fullWindow === false
  const coverageReady = market.rollingCoverageAvailable && market.fullWindow === true && market.measurementReady && market.eligibleSeconds > 0 && market.coverageFraction !== null && market.coverageTargetFraction !== null
  const coverageGapPp = coverageReady ? (market.coverageFraction! - market.coverageTargetFraction!) * 100 : null
  const gapSize = coverageGapPp !== null && Math.abs(coverageGapPp) < 0.05 ? '<0.1' : Math.abs(coverageGapPp ?? 0).toFixed(1)
  const targetPctLabel = market.coverageTargetFraction === null
    ? '—'
    : new Intl.NumberFormat('en', { style: 'percent', maximumFractionDigits: 2 }).format(market.coverageTargetFraction)
  const missingCoverageReason = market.measurementReason === 'no_eligible_time'
    ? market.market === 'perpetual' && perpetualBuyPaused
      ? 'BUY paused by long inventory limit'
      : 'No eligible time in this window'
    : market.measurementReason === 'eligibility_history_unavailable'
      ? 'Eligibility history unavailable'
      : null

  return (
    <Surface id={`market-card-${market.market}`} className="flex scroll-mt-24 flex-col justify-between space-y-4 p-4 sm:p-5">
      <div className="space-y-4">
        {/* Card Header */}
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-base font-bold text-app-text">{market.pair ?? market.market}</h3>
            <span className="rounded bg-app-surface-muted px-2 py-0.5 text-2xs font-semibold uppercase tracking-wider text-app-muted">
              {market.market === 'spot' ? 'Spot' : 'Perp'}
            </span>
            {!orderCountsObserved && <Badge tone="neutral" size="sm">QUOTE STATE UNKNOWN</Badge>}
            {hasConfirmedNoActiveQuotes && <Badge tone="neutral" size="sm">NO ACTIVE QUOTES</Badge>}
            {hasConfirmedOneSidedOrders && <Badge tone="warning" size="sm">ONE-SIDED</Badge>}
            {hasConfirmedTwoSidedQuotes && <Badge tone="success" size="sm">TWO-SIDED</Badge>}
          </div>
          {onQuoteDetails && (
            <button
              type="button"
              onClick={() => onQuoteDetails(market.market)}
              className="inline-flex items-center gap-1 rounded text-xs font-semibold text-app-action hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
            >
              <span>Quote details</span>
              <ArrowUpRight size={13} aria-hidden="true" />
            </button>
          )}
        </div>

        {/* Spread Bullet Gauge + Order Tick Strip */}
        <div className="rounded-card border border-app-border/70 bg-app-bg p-3">
          <div className="flex items-baseline justify-between gap-2">
            <div>
              <div className="text-2xs text-app-muted">Best Bid</div>
              <span
                className={cn('font-mono text-base font-bold tabular-nums cursor-help', market.bestBid ? 'text-app-success' : 'text-app-muted')}
                title="Bot's best active bid price on the exchange"
              >
                {market.bestBid ? formatPrice(market.bestBid) : '—'}
              </span>
            </div>

            <div className="text-center">
              <div
                className="inline-flex items-center justify-center gap-1 text-2xs text-app-muted"
              >
                <span>Own spread / target</span>
                <GlossaryTooltip term="own_spread" iconSize={12} />
              </div>
              <div className="flex items-baseline justify-center gap-1 font-mono tabular-nums">
                <span
                  className={cn(
                    'text-sm font-bold',
                    actualBps === null ? 'text-app-muted' : targetBps === null ? 'text-app-text' : spreadMet ? 'text-app-success' : 'text-app-danger',
                  )}
                >
                  {ownSpread}
                </span>
                <span className="text-2xs text-app-muted">/ {plannedSpread}</span>
              </div>
            </div>

            <div className="text-right">
              <div className="text-2xs text-app-muted">Best Ask</div>
              <span
                className={cn('font-mono text-base font-bold tabular-nums cursor-help', market.bestAsk ? 'text-app-danger' : 'text-app-muted')}
                title="Bot's best active ask price on the exchange"
              >
                {market.bestAsk ? formatPrice(market.bestAsk) : '—'}
              </span>
            </div>
          </div>

          {/* Spread Bullet Bar with vertical target marker */}
          <div
            className="relative mt-2.5 h-2 w-full rounded-pill bg-app-surface-muted"
            role="img"
            aria-label={`Own spread ${ownSpread} compared to target ${plannedSpread}`}
            title={`Spread: ${ownSpread} · Target: ${plannedSpread}`}
          >
            {actualBps !== null && (
              <div
                className={cn(
                  'h-full rounded-pill transition-[width] duration-300',
                  targetBps === null ? 'bg-app-action' : spreadMet ? 'bg-app-success' : 'bg-app-danger',
                )}
                style={{ width: `${Math.max(3, actualBarPct)}%` }}
              />
            )}
            {targetMarkerPct !== null && (
              <div
                className="absolute -bottom-1 -top-1 w-0.5 rounded-full bg-app-text"
                style={{ left: `${targetMarkerPct}%` }}
                title={`Planned width target: ${plannedSpread}`}
              />
            )}
          </div>

          {referenceMid === null && (
            <p className="mt-2 text-xs text-app-muted">Reference mid unavailable. Order distances cannot be calculated.</p>
          )}
          <OrderTickStrip
            market={market}
            orders={orders}
            hasConfirmedNoBuyOrders={hasConfirmedNoBuyOrders}
            bidNum={bidNum}
            askNum={askNum}
          />
        </div>

        {/* Mirrored Depth Butterfly Chart (accessible incremental depth table) */}
        {depthRows && depthRows.length > 0 && (
          <div
            className="rounded-card border border-app-border/60 bg-app-surface-muted/20 p-3"
            title={`Incremental own-order depth by band from mid (basis: ${referenceMid})`}
          >
            <div className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
              <span className="inline-flex items-center gap-1 text-2xs font-bold uppercase tracking-wider text-app-muted">
                <span>Depth Ladder</span>
                <GlossaryTooltip term="depth_ladder" iconSize={12} />
              </span>
              <span className="text-2xs text-app-muted">Value of the bot’s working orders by distance from mid price.</span>
            </div>

            <table className="w-full border-collapse text-xs" aria-label="Incremental depth by distance from mid">
              <thead>
                <tr className="text-2xs text-app-muted">
                  <th scope="col" className="pb-1.5 text-left font-semibold text-app-success">BUY depth (USDT)</th>
                  <th scope="col" className="w-24 pb-1.5 text-center font-semibold text-app-muted">Distance from mid</th>
                  <th scope="col" className="pb-1.5 text-right font-semibold text-app-danger">SELL depth (USDT)</th>
                </tr>
              </thead>
              <tbody>
                {depthRows.map((row) => {
                  const bidPct = (row.deltaBid / maxDepthDelta) * 100
                  const askPct = (row.deltaAsk / maxDepthDelta) * 100
                  return (
                    <tr key={row.offsetBps} className="border-t border-app-border/30">
                      <td
                        className="py-1.5 pr-2 align-middle"
                        title={`Incremental BUY depth in ${row.bandLabel}`}
                      >
                        <div className="flex items-center justify-end gap-2">
                          <span className="shrink-0 font-mono text-2xs font-semibold tabular-nums text-app-success">
                            {!hasConfirmedNoBuyOrders ? row.deltaBidStr : ''}
                          </span>
                          <div className="flex h-4 min-w-[44px] flex-1 justify-end overflow-hidden rounded-l bg-app-surface-muted/60" aria-hidden="true">
                            {!hasConfirmedNoBuyOrders && row.deltaBid > 0 ? (
                              <div
                                className="h-full rounded-l bg-app-success/80 transition-[width] duration-300"
                                style={{ width: `${Math.max(5, bidPct)}%` }}
                              />
                            ) : hasConfirmedNoBuyOrders ? (
                              <div className="h-full w-full rounded-l border border-dashed border-app-warning/40 bg-app-warning/5" />
                            ) : null}
                          </div>
                        </div>
                      </td>

                      <th scope="row" className="whitespace-nowrap px-1.5 py-1.5 text-center font-mono text-2xs font-semibold text-app-muted">
                        {row.bandLabel}
                      </th>

                      <td
                        className="py-1.5 pl-2 align-middle"
                        title={`Incremental SELL depth in ${row.bandLabel}`}
                      >
                        <div className="flex items-center justify-start gap-2">
                          <div className="flex h-4 min-w-[44px] flex-1 justify-start overflow-hidden rounded-r bg-app-surface-muted/60" aria-hidden="true">
                            {row.deltaAsk > 0 && (
                              <div
                                className="h-full rounded-r bg-app-danger/80 transition-[width] duration-300"
                                style={{ width: `${Math.max(5, askPct)}%` }}
                              />
                            )}
                          </div>
                          <span className="shrink-0 font-mono text-2xs font-semibold tabular-nums text-app-danger">
                            {row.deltaAskStr}
                          </span>
                        </div>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Inline 30-Minute Coverage Barcode — visible directly on card */}
      <div className="border-t border-app-border/60 pt-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-1.5">
            <span className="text-xs font-bold text-app-text">30m eligible coverage</span>
            <GlossaryTooltip term="eligible_coverage" iconSize={13} />
            <button
              type="button"
              onClick={() => setShowSlaHelp((v) => !v)}
              aria-label="Toggle SLA state definitions"
              aria-expanded={showSlaHelp}
              className={cn(
                'inline-flex items-center justify-center rounded p-0.5 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action',
                showSlaHelp ? 'bg-app-action/15 text-app-action' : 'text-app-muted hover:bg-app-surface-muted hover:text-app-text',
              )}
              title="Click to view SLA state definitions"
            >
              <Info size={13} aria-hidden="true" />
            </button>
          </div>

          <div className="flex items-baseline gap-2">
            {collecting ? (
              <span className="font-mono text-xs font-bold tabular-nums text-app-text">
                Collecting {Math.floor(w.elapsedSeconds / 60)} / 30 min
              </span>
            ) : coverageReady ? (
              <>
                <span
                  className={cn(
                    'font-mono text-base font-bold tabular-nums',
                    (coverageGapPp ?? 0) >= 0 ? 'text-app-success' : 'text-app-warning',
                  )}
                >
                  {(market.coverageFraction! * 100).toFixed(1)}%
                </span>
                <span className={cn('text-2xs font-medium', (coverageGapPp ?? 0) >= 0 ? 'text-app-success' : 'text-app-danger')}>
                  {coverageGapPp === 0 ? 'At target' : `${gapSize} pp ${(coverageGapPp ?? 0) > 0 ? 'above' : 'below'} ${targetPctLabel}`}
                </span>
              </>
            ) : (
              <span className="text-xs text-app-muted">
                {missingCoverageReason ?? (market.rollingCoverageAvailable ? 'Unverified' : 'Unavailable')}
              </span>
            )}
          </div>
        </div>

        {/* Inline SLA Explanation Guide */}
        {showSlaHelp && (
          <div className="mt-2 rounded-card border border-app-border bg-app-bg p-3 text-xs leading-relaxed">
            <div className="flex items-center justify-between border-b border-app-border/50 pb-1.5">
              <span className="flex items-center gap-1.5 font-semibold text-app-text">
                <Info size={13} className="text-app-action" aria-hidden="true" />
                30-Minute Rolling SLA States
              </span>
              <button
                type="button"
                onClick={() => setShowSlaHelp(false)}
                className="text-2xs font-medium text-app-muted hover:text-app-text"
              >
                Close
              </button>
            </div>
            <div className="mt-2 space-y-1.5 text-2xs">
              <div className="flex items-start gap-2">
                <span className="mt-1 h-2 w-2 shrink-0 rounded-full bg-app-action" aria-hidden="true" />
                <div>
                  <span className="font-semibold text-app-text">Eligible:</span>{' '}
                  <span className="text-app-muted">Time when the bot was eligible to quote. Two-sided coverage is measured separately.</span>
                </div>
              </div>
              <div className="flex items-start gap-2">
                <span className="mt-1 h-2 w-2 shrink-0 rounded-full bg-app-warning" aria-hidden="true" />
                <div>
                  <span className="font-semibold text-app-warning">Not eligible:</span>{' '}
                  <span className="text-app-muted">Bot is running but restricted by risk guards, inventory limits, insufficient balance, or wide spread.</span>
                </div>
              </div>
              <div className="flex items-start gap-2">
                <span className="mt-1 h-2 w-2 shrink-0 rounded-full bg-app-border" aria-hidden="true" />
                <div>
                  <span className="font-semibold text-app-text">Unverified:</span>{' '}
                  <span className="text-app-muted">Market data unconfirmed or connection dropped. Cannot verify quoting status, counted against SLA.</span>
                </div>
              </div>
            </div>
          </div>
        )}

        {/* Collecting progress bar */}
        {collecting && (
          <div className="mt-2 space-y-1">
            <div
              className="h-2 overflow-hidden rounded-pill bg-app-surface-muted"
              role="progressbar"
              aria-label={`${market.market === 'spot' ? 'Spot' : 'Perp'} coverage window`}
              aria-valuemin={0}
              aria-valuemax={30}
              aria-valuenow={Math.min(30, Math.floor(w.elapsedSeconds / 60))}
            >
              <div
                className="h-full rounded-pill bg-app-action transition-[width] duration-300"
                style={{ width: `${Math.min(100, Math.max(0, w.elapsedSeconds / 18))}%` }}
              />
            </div>
            <p className="text-right text-2xs text-app-muted">
              {market.coverageFraction === null ? 'Coverage pending' : `Provisional ${(market.coverageFraction * 100).toFixed(1)}%`} · target {targetPctLabel}
            </p>
          </div>
        )}

        {/* 30-Minute Chronological Barcode or Honest Proportional Totals */}
        {minuteSlots.length > 0 ? (
          <div className="mt-2">
            <div
              className="flex h-6 w-full items-stretch gap-[2px] rounded-button border border-app-border/60 bg-app-bg p-1"
              role="group"
              aria-label={market.fullWindow ? '30-minute status timeline' : 'Partial coverage timeline'}
            >
              {minuteSlots.map((slot) => {
                const isPinned = pinnedMinuteIdx === slot.index
                return (
                  <button
                    key={slot.index}
                    type="button"
                    aria-pressed={isPinned}
                    onClick={() => setPinnedMinuteIdx((prev) => (prev === slot.index ? null : slot.index))}
                    onMouseEnter={() => setHoveredMinute(slot.tooltip)}
                    onMouseLeave={() => setHoveredMinute(null)}
                    onFocus={() => setHoveredMinute(slot.tooltip)}
                    onBlur={() => setHoveredMinute(null)}
                    aria-label={slot.tooltip}
                    title={`${slot.tooltip} · Click to ${isPinned ? 'unpin' : 'pin'}`}
                    className={cn(
                      'flex-1 rounded-[1px] transition-opacity hover:opacity-80 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-app-action',
                      slot.status === 'eligible' && 'bg-app-action',
                      slot.status === 'not_eligible' && 'bg-app-warning',
                      slot.status === 'unverified' && 'bg-app-border',
                      slot.status === 'unobserved' && 'border-t border-dashed border-app-border/50 bg-app-surface-muted/40',
                      isPinned && 'z-10 ring-2 ring-app-text',
                    )}
                  />
                )
              })}
            </div>
            <div className="mt-1 flex items-center justify-between gap-2 text-2xs text-app-muted">
              <span>{market.fullWindow ? '30m ago' : 'First observed'}</span>
              <span className="inline-flex min-w-0 items-center gap-1 font-mono tabular-nums text-app-text">
                <span className="truncate">
                  {hoveredMinute
                    ?? (pinnedMinuteIdx !== null ? minuteSlots[pinnedMinuteIdx]?.tooltip : null)
                    ?? `Target ${targetPctLabel} · Gap ${w.quotingAbsentSeconds === null ? '—' : formatSeconds(w.quotingAbsentSeconds)}`}
                </span>
                {pinnedMinuteIdx !== null && !hoveredMinute && (
                  <button
                    type="button"
                    onClick={() => setPinnedMinuteIdx(null)}
                    aria-label="Unpin minute detail"
                    className="shrink-0 rounded p-0.5 text-app-muted hover:bg-app-surface-muted hover:text-app-text"
                  >
                    <X size={11} aria-hidden="true" />
                  </button>
                )}
              </span>
              <span>Now</span>
            </div>
          </div>
        ) : (w.elapsedSeconds > 0 ? <CoverageTimeBreakdown market={market} elapsed={elapsed} /> : null)}

        {!market.rollingCoverageAvailable && (
          <div className="mt-2">
            <BackendGapChip detail="Eligible rolling coverage data is currently unavailable." />
          </div>
        )}

        {/* Quoting Gap + Diagnosis (surfaced cleanly when active) */}
        {hasIssueDiagnosis && (
          <div className="mt-2.5 space-y-1 rounded-button border border-app-warning/35 bg-app-warning/10 px-3 py-2 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-app-muted">Continuous quoting gap</span>
              <span
                className={cn(
                  'font-mono font-bold tabular-nums',
                  (w.quotingAbsentSeconds ?? 0) > 60 ? 'text-app-danger' : (w.quotingAbsentSeconds ?? 0) > 20 ? 'text-app-warning' : 'text-app-text',
                )}
                title="Thresholds: >20s warning (replacement delay after fill), >60s danger (quoting disruption)."
              >
                {w.quotingAbsentSeconds === null ? '—' : formatSeconds(w.quotingAbsentSeconds)}
              </span>
            </div>
            {w.diagnosis && <p className="text-app-text">{w.diagnosis}</p>}
          </div>
        )}

        {/* Operator Technical Micro-Strip */}
        {mode === 'operator' && market.rollingCoverageAvailable && (
          <div className="mt-2.5 space-y-0.5 text-2xs text-app-muted">
            <p className="font-mono tabular-nums">
              Total-time coverage {market.totalTimeCoverageFraction !== null ? `${(market.totalTimeCoverageFraction * 100).toFixed(1)}%` : '—'} · eligible coverage {market.coverageFraction !== null ? `${(market.coverageFraction * 100).toFixed(1)}%` : '—'}
            </p>
            {overallMet && (
              <p className="font-mono tabular-nums">
                Eligible {formatDuration(market.eligibleSeconds)} · restricted {formatDuration(market.restrictedSeconds)} · eligibility unknown {formatDuration(market.eligibilityUnknownSeconds)}
              </p>
            )}
            {(!market.measurementReady || market.eligibleSeconds === 0 || market.fullWindow !== true) && (
              <p className="font-medium text-app-warning">
                Target unqualified{market.measurementReason ? `: ${market.measurementReason}` : ''}
              </p>
            )}
          </div>
        )}
      </div>
    </Surface>
  )
}

/**
 * Zone 2 — Visual-First Liquidity & Working Orders.
 * Shows Spread Bullet Gauge, Price-Axis Order Tick Strip, Mirrored Depth Butterfly Chart,
 * and an always-visible 30-Minute Eligible Coverage Barcode per market.
 */
export function LiquidityVerdictCard({
  markets,
  mode,
  ordersByMarket,
  onQuoteDetails,
  perpetualBuyPaused,
}: {
  markets: LiquidityMarketView[]
  mode: DetailMode
  ordersByMarket?: Record<string, WorkingOrders>
  onQuoteDetails?: (market: string) => void
  perpetualBuyPaused?: boolean
}) {
  const sorted = [...markets].sort((a, b) => Number(isMet(a)) - Number(isMet(b)))
  return (
    <div className={cn('grid grid-cols-1 gap-4 sm:gap-5', sorted.length > 1 && 'xl:grid-cols-2')}>
      {sorted.map((market) => (
        <MarketVerdict
          key={market.market}
          market={market}
          mode={mode}
          orders={ordersByMarket?.[market.market]}
          onQuoteDetails={onQuoteDetails}
          perpetualBuyPaused={perpetualBuyPaused}
        />
      ))}
    </div>
  )
}
