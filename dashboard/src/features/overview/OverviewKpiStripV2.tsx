import { Link } from '@tanstack/react-router'
import { Info } from 'lucide-react'
import { Surface } from '../../shared/components/Surface'
import { cn } from '../../shared/utils/cn'
import { formatAmount } from '../../shared/utils/formatters'

import { BackendGapChip } from './BackendGapChip'
import { formatQuantityForDisplay } from './formatNumbers'
import { parseAmount } from './parseAmount'
import type { OverviewModel } from './model'
import type { CapitalRiskView, LiquidityMarketView } from './supplement'

function KpiTile({ label, tooltip, className, children }: { label: string; tooltip?: string; className?: string; children: React.ReactNode }) {
  return (
    <Surface className={cn('p-3.5 sm:p-4', className)}>
      <div className="flex items-center gap-1.5">
        <span className="text-[11px] font-medium uppercase tracking-wider text-app-muted">{label}</span>
        {tooltip && (
          <span className="cursor-help text-app-muted/70 hover:text-app-text" title={tooltip}>
            <Info size={11} aria-hidden="true" />
          </span>
        )}
      </div>
      <div className="mt-2">{children}</div>
    </Surface>
  )
}

function BigValue({ children, tone }: { children: React.ReactNode; tone?: 'default' | 'positive' | 'negative' }) {
  return (
    <span
      className={cn(
        'font-mono text-xl font-bold tabular-nums sm:text-2xl',
        tone === 'positive' ? 'text-app-success' : tone === 'negative' ? 'text-app-danger' : 'text-app-text',
      )}
    >
      {children}
    </span>
  )
}

function TargetLine({ children, met }: { children: React.ReactNode; met?: boolean }) {
  return <p className={cn('text-xs', met === undefined ? 'text-app-muted' : met ? 'text-app-success' : 'text-app-danger')}>{children}</p>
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

function MetricRow({
  label,
  target,
  onClick,
  children,
  stacked = false,
}: {
  stacked?: boolean
  label: string
  target: string
  onClick?: () => void
  children: React.ReactNode
}) {
  const content = (
    <>
      <span className="min-w-0 shrink text-[11px] font-medium uppercase tracking-wider text-app-muted">{label}</span>
      <span className="flex min-w-0 flex-wrap items-baseline gap-1.5 font-mono">
        {children}
        <span className="text-[10px] font-normal text-app-muted">/ {target}</span>
      </span>
    </>
  )
  return onClick ? (
    <button
      type="button"
      onClick={onClick}
      className={cn('flex w-full min-w-0 flex-wrap items-baseline justify-between gap-2 rounded px-0.5 text-left hover:bg-app-surface-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action', stacked && 'flex-col items-start')}
      title={`View ${label.toLowerCase()} details`}
    >
      {content}
    </button>
  ) : (
    <div className="flex w-full items-baseline justify-between gap-2">{content}</div>
  )
}

function scrollToAndFlash(id: string) {
  const el = document.getElementById(id)
  if (!el) return
  el.scrollIntoView({ behavior: 'smooth', block: 'center' })
  el.classList.add('ring-2', 'ring-app-action', 'rounded-card')
  window.setTimeout(() => el.classList.remove('ring-2', 'ring-app-action', 'rounded-card'), 1600)
}

/**
 * KPI strip — 4 tile số to, mỗi chỉ số có target cạnh actual.
 * Chỉ trình bày số liệu; verdict đạt/chưa đạt nằm duy nhất ở LiquidityVerdictCard
 * (UI-STRUCTURE-PLAN mục 3.2 quy tắc 2 — KPI không lặp headline verdict).
 */
export function OverviewKpiStripV2({
  liquidity,
  capital,
  accounts,
  onViewBalances,
}: {
  liquidity: LiquidityMarketView[]
  capital: CapitalRiskView
  accounts?: OverviewModel['accounts']
  onViewBalances?: () => void
}) {
  const spreadsKnown = liquidity.length > 0 && liquidity.every(m => m.spreadActualBps !== null && m.spreadTargetBps !== null)
  const anySpreadExceeded = liquidity.some(m => m.spreadActualBps !== null && m.spreadTargetBps !== null && m.spreadActualBps > m.spreadTargetBps)
  const allSpreadsMet = anySpreadExceeded ? false : spreadsKnown ? true : undefined
  const spreadUnknownDetail = liquidity.length === 0 || liquidity.some(m => m.spreadActualBps === null)
    ? 'Spread unavailable — two working sides required' : 'Spread target unavailable'

  const net = capital.netPosition
  const accountEquityObservation = capital.accountEquity
  const accountEquity = accountEquityObservation?.available ? accountEquityObservation.value : null
  const venueLabel = resolveVenueLabel(accountEquity?.source, accounts?.[0]?.balances[0]?.connector)

  return (
    <div className="grid grid-cols-1 gap-3 sm:gap-4 md:grid-cols-2 xl:grid-cols-4">
      <KpiTile
        label="Own spread vs planned width"
        tooltip="Difference between best bid and best ask compared to session target. 1 bps = 0.01% (0.0001)."
      >
        <div className="space-y-2.5">
          {liquidity.map((m) => {
            const met = m.spreadTargetBps !== null && m.spreadActualBps !== null ? m.spreadActualBps <= m.spreadTargetBps : undefined
            return (
              <MetricRow
                key={m.market}
                label={m.market === 'spot' ? 'Spot' : 'Perp'}
                target={m.spreadTargetBps !== null ? `${formatAmount(m.spreadTargetBps, 2)} bps` : '—'}
                onClick={() => scrollToAndFlash(`market-card-${m.market}`)}
              >
                <BigValue tone={met === undefined ? 'default' : met ? 'positive' : 'negative'}>
                  {formatAmount(m.spreadActualBps, 2)}
                </BigValue>
                {m.spreadActualBps !== null && (
                  <span className="text-[10px] font-normal text-app-muted cursor-help" title="Basis points (1 bps = 0.01% = 0.0001)">bps</span>
                )}
              </MetricRow>
            )
          })}
          <TargetLine met={allSpreadsMet}>
            {allSpreadsMet === undefined ? spreadUnknownDetail : allSpreadsMet ? 'Own spreads within planned width' : 'Own spreads wider than planned width'}
          </TargetLine>
        </div>
      </KpiTile>

      <KpiTile
        label="Eligible coverage (two-sided)"
        tooltip="Two-sided eligible time divided by eligible plus unverified time in the last 30 minutes. Restricted time is excluded."
      >
        <div className="space-y-2.5">
          {liquidity.map((m) => {
            const collecting = m.rollingCoverageAvailable && m.fullWindow === false
            const ready = m.rollingCoverageAvailable && m.fullWindow === true && m.measurementReady && m.eligibleSeconds > 0 && m.coverageFraction !== null && m.coverageTargetFraction !== null
            const gap = ready ? (m.coverageFraction! - m.coverageTargetFraction!) * 100 : null
            const gapSize = gap !== null && Math.abs(gap) < 0.05 ? '<0.1' : Math.abs(gap ?? 0).toFixed(1)
            const targetLabel = m.coverageTargetFraction === null
              ? '—' : new Intl.NumberFormat('en', { style: 'percent', maximumFractionDigits: 2 }).format(m.coverageTargetFraction)
            const missingReason = m.measurementReason === 'no_eligible_time'
              ? m.market === 'perpetual' && capital.guardsSummary.perpetualBuyPaused
                ? 'BUY paused by long inventory limit'
                : 'No eligible time in this window'
              : m.measurementReason === 'eligibility_history_unavailable'
                ? 'Eligibility history unavailable'
                : null
            return (
              <div key={m.market} className="space-y-1">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[11px] font-medium uppercase tracking-wider text-app-muted">{m.market === 'spot' ? 'Spot' : 'Perp'}</span>
                  <button type="button" onClick={() => scrollToAndFlash(`market-card-${m.market}`)} className="text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action rounded">
                    {collecting ? (
                      <span className="text-sm font-semibold tabular-nums text-app-text">Collecting {Math.floor(m.why.elapsedSeconds / 60)} / 30 min</span>
                    ) : ready ? (
                      <span className="font-mono text-sm font-bold text-app-text">{(m.coverageFraction! * 100).toFixed(1)}%</span>
                    ) : <span className="font-mono text-sm font-bold text-app-muted">—</span>}
                  </button>
                </div>
                {collecting && (
                  <>
                    <div className="h-1.5 overflow-hidden rounded-full bg-app-surface-muted" role="progressbar" aria-label={`${m.market === 'spot' ? 'Spot' : 'Perp'} coverage window`} aria-valuemin={0} aria-valuemax={30} aria-valuenow={Math.min(30, Math.floor(m.why.elapsedSeconds / 60))}>
                      <div className="h-full rounded-full bg-app-action" style={{ width: `${Math.min(100, Math.max(0, m.why.elapsedSeconds / 18))}%` }} />
                    </div>
                    <p className="text-right text-[11px] text-app-muted">{m.coverageFraction === null ? 'Coverage pending' : `Provisional ${(m.coverageFraction * 100).toFixed(1)}%`} · target {targetLabel}</p>
                  </>
                )}
                {gap !== null && (
                  <>
                    <p className="text-xs text-app-muted">Target {targetLabel} · last 30 min</p>
                    <TargetLine met={gap >= 0}>{gap === 0 ? 'At target' : `${gapSize} pp ${gap > 0 ? 'above' : 'below'} target`}</TargetLine>
                  </>
                )}
                {!collecting && !ready && <TargetLine>{missingReason ?? (m.rollingCoverageAvailable ? 'Coverage cannot be assessed' : 'Eligible rolling coverage unavailable')}</TargetLine>}
                {m.rollingCoverageAvailable && (
                  <p className="text-xs text-app-muted">
                    {formatAmount(m.eligibleSeconds, 1)} s eligible · {formatAmount(m.eligibilityUnknownSeconds, 1)} s unverified
                    {m.restrictedSeconds > 0 && <span className="block">{formatAmount(m.restrictedSeconds, 1)} s restricted</span>}
                  </p>
                )}
              </div>
            )
          })}
          {liquidity.some(m => !m.rollingCoverageAvailable) && <BackendGapChip detail="Eligible rolling coverage data unavailable (status.overview.markets[].coverage)." />}
        </div>
      </KpiTile>

      <KpiTile
        label="Net position & PnL"
        tooltip="Directional inventory exposure across perpetual positions and unrealized profit/loss."
      >
        <div className="space-y-2.5">
          <MetricRow
            label={net.pair ?? 'Perp'}
            target={net.inventoryLimit === null ? '—' : `limit ${formatQuantityForDisplay(net.inventoryLimit) ?? net.inventoryLimit}`}
            onClick={() => scrollToAndFlash('capital-risk-card')}
          >
            <BigValue tone={net.side === 'LONG' ? 'positive' : net.side === 'SHORT' ? 'negative' : 'default'}>
              {!net.observed || net.amount === '—' ? '—' : net.side === 'FLAT' ? 'FLAT' : `${net.side} ${net.amount}`}
            </BigValue>
          </MetricRow>
          <div className="flex items-baseline justify-between gap-1.5 text-xs">
            <div className="flex items-baseline gap-1.5">
              <span className="text-app-muted">PnL:</span>
              <span className={cn('font-mono font-bold tabular-nums', (parseAmount(net.pnlUsdt) ?? 0) >= 0 ? 'text-app-success' : 'text-app-danger')}>
                {net.pnlUsdt !== null ? `${net.pnlUsdt} USDT` : '—'}
              </span>
            </div>
            <Link
              to="/statistics"
              className="text-xs font-medium text-app-action hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-app-action rounded-xs"
            >
              View report <span aria-hidden="true">→</span>
              <span className="sr-only"> for net position and PnL</span>
            </Link>
          </div>
          {!net.observed && <TargetLine>Net position unavailable — check individual positions</TargetLine>}
        </div>
      </KpiTile>

      <KpiTile
        label="Trading balances"
        tooltip="Account equity in USD, including position PnL. Open balances for asset-level details."
      >
        <div className="space-y-2.5">
          {accountEquity ? (
            <>
              <BigValue>{`${formatAmount(accountEquity.total_usd, 2)} USD`}</BigValue>
              <TargetLine>{venueLabel} account equity · includes position PnL{accountEquityObservation?.available && accountEquityObservation.stale ? ' · stale' : ''}</TargetLine>
              <TargetLine>Updated {accountEquityObservation?.available && accountEquityObservation.observedAt ? new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(accountEquityObservation.observedAt)) : 'time unavailable'}</TargetLine>
              <TargetLine>Source: {accountEquity.source}</TargetLine>
              {onViewBalances && (
                <div className="flex justify-end pt-0.5">
                  <button
                    type="button"
                    onClick={onViewBalances}
                    className="text-xs font-medium text-app-action hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-app-action rounded-xs"
                  >
                    View balances →
                  </button>
                </div>
              )}
            </>
          ) : (
            <>
              <BigValue>—</BigValue>
              <TargetLine>{accountEquityObservation?.available && accountEquityObservation.stale ? 'Account equity is stale' : 'Account equity unavailable'}</TargetLine>
              {onViewBalances && (
                <div className="flex justify-end pt-0.5">
                  <button
                    type="button"
                    onClick={onViewBalances}
                    className="text-xs font-medium text-app-action hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-app-action rounded-xs"
                  >
                    View balances →
                  </button>
                </div>
              )}
            </>
          )}
        </div>
      </KpiTile>
    </div>
  )
}
