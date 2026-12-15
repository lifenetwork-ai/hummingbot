import { ChevronDown, Coins } from 'lucide-react'
import type { ReportingSeries } from '../reporting/series'
import { FloatingTooltip } from '../../shared/components/FloatingTooltip'
import { Surface } from '../../shared/components/Surface'
import { formatUsdt } from '../../shared/utils/formatters'
import { cn } from '../../shared/utils/cn'
import { useChartInspection } from './useChartInspection'

export interface DailyFundingChartProps {
  series: ReportingSeries
  isLoading?: boolean
}

function formatCompactFunding(val: number): string {
  const abs = Math.abs(val)
  let str = ''
  if (abs >= 1_000_000) {
    const m = abs / 1_000_000
    str = `${m >= 10 ? Math.round(m) : m.toFixed(1).replace(/\.0$/, '')}M`
  } else if (abs >= 1_000) {
    const k = abs / 1_000
    str = `${k >= 10 ? Math.round(k) : k.toFixed(1).replace(/\.0$/, '')}K`
  } else if (abs > 0 && abs < 10) {
    str = abs.toFixed(2)
  } else {
    str = Math.round(abs).toString()
  }
  return val < 0 ? `-${str}` : (val > 0 ? `+${str}` : '0')
}

function formatDayLabel(dayStr: string): string {
  const parts = dayStr.split('-')
  if (parts.length === 3) {
    return `${parts[2]}/${parts[1]}`
  }
  return dayStr
}

export function DailyFundingChart({ series, isLoading }: DailyFundingChartProps) {
  const {
    containerRef,
    tooltipKey,
    activeKey,
    pinnedKey,
    anchor,
    getItemHandlers,
    selectTableRow,
  } = useChartInspection()

  const sortedDays = series.map((row) => ({
    day: row.day,
    funding_received: row.fundingReceived,
    funding_paid: row.fundingPaid,
    funding_net: row.fundingNet,
  }))
  const maxNet = Math.max(...sortedDays.map((day) => Math.abs(Number(day.funding_net) || 0)), 1)
  const tooltipData = tooltipKey ? sortedDays.find((day) => day.day === tooltipKey) ?? null : null
  const tooltipNet = Number(tooltipData?.funding_net) || 0

  return (
    <Surface className="p-5 md:p-6">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-app-border/80 pb-3">
        <div className="flex items-center gap-2">
          <Coins size={18} className="text-app-accent" />
          <h3 className="font-heavy text-base font-bold text-app-text">
            Daily Funding Payments
          </h3>
        </div>
        <div className="flex items-center gap-3 text-[11px] text-app-muted">
          <span className="flex items-center gap-1">
            <span className="h-2.5 w-2.5 rounded-sm bg-app-success" /> Net income (+)
          </span>
          <span className="flex items-center gap-1">
            <span className="h-2.5 w-2.5 rounded-sm bg-app-danger" /> Net paid (-)
          </span>
          <span>· Unit: USDT</span>
        </div>
      </div>

      <div className="mt-5">
        {isLoading ? (
          <div className="p-8 text-center text-xs text-app-muted">Loading funding data...</div>
        ) : sortedDays.length === 0 ? (
          <div className="p-8 text-center text-xs text-app-muted">
            No funding rate data within the observed range.
          </div>
        ) : (
          <div ref={containerRef}>
            {/* Vertical Bipolar (Diverging) Chart Area */}
            <div className="relative h-64 sm:h-72 w-full pt-6 pb-2">
              {/* Baseline at 50% and Grid Lines */}
              <div className="absolute inset-x-0 bottom-6 top-6 flex flex-col justify-between pointer-events-none" aria-hidden="true">
                <div className="border-b border-dashed border-app-border/40 w-full" />
                <div className="border-b-2 border-app-text/40 w-full relative">
                  <span className="absolute -left-1 -top-2.5 text-[9px] font-mono tabular-nums text-app-muted bg-app-surface px-1">0</span>
                </div>
                <div className="border-b border-dashed border-app-border/40 w-full" />
              </div>

              {/* Columns Container */}
              <div className="relative h-full flex items-center justify-between sm:justify-around gap-2 sm:gap-4 overflow-x-auto min-w-full px-2 pb-6">
                {sortedDays.map((d) => {
                  const net = Number(d.funding_net) || 0
                  const isActive = activeKey === d.day
                  const isPinned = pinnedKey === d.day
                  const magnitudePct = Math.min(100, (Math.abs(net) / maxNet) * 100)

                  return (
                    <div
                      key={d.day}
                      {...getItemHandlers(d.day)}
                      className={cn(
                        'relative flex flex-col items-center flex-1 max-w-[84px] min-w-[52px] h-full justify-between rounded-md px-1 cursor-pointer group select-none transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action',
                        isActive ? 'bg-app-surface-muted/45' : 'hover:bg-app-surface-muted/25',
                      )}
                      role="button"
                      tabIndex={0}
                      aria-pressed={isPinned}
                      aria-label={`Funding for ${d.day}: Net ${d.funding_net !== null && net > 0 ? '+' : ''}${formatUsdt(d.funding_net)}`}
                    >
                      {/* Upper half: positive funding bar */}
                      <div className="w-full flex-1 flex flex-col justify-end items-center pb-0.5">
                        {net > 0 && (
                          <div
                            className={cn(
                              'w-full bg-app-success rounded-t-md transition-[opacity,filter,border-color] duration-150 flex items-center justify-center overflow-hidden border shadow-xs',
                              isActive ? 'border-app-success brightness-110' : 'border-app-success/40 group-hover:brightness-105',
                            )}
                            style={{ height: `${Math.max(14, magnitudePct)}%` }}
                          >
                            {magnitudePct >= 25 && (
                              <span className="font-mono tabular-nums text-[10px] font-bold text-white tracking-tight drop-shadow-xs px-0.5 truncate">
                                {formatCompactFunding(net)}
                              </span>
                            )}
                          </div>
                        )}
                      </div>

                      {/* Lower half: negative funding bar */}
                      <div className="w-full flex-1 flex flex-col justify-start items-center pt-0.5">
                        {net < 0 && (
                          <div
                            className={cn(
                              'w-full bg-app-danger rounded-b-md transition-[opacity,filter,border-color] duration-150 flex items-center justify-center overflow-hidden border shadow-xs',
                              isActive ? 'border-app-danger brightness-110' : 'border-app-danger/40 group-hover:brightness-105',
                            )}
                            style={{ height: `${Math.max(14, magnitudePct)}%` }}
                          >
                            {magnitudePct >= 25 && (
                              <span className="font-mono tabular-nums text-[10px] font-bold text-white tracking-tight drop-shadow-xs px-0.5 truncate">
                                {formatCompactFunding(net)}
                              </span>
                            )}
                          </div>
                        )}
                        {d.funding_net === null && <span className="text-xs text-app-muted">—</span>}
                        {d.funding_net !== null && net === 0 && (
                          <div className="w-full h-1 bg-app-border rounded-full" />
                        )}
                      </div>

                      {/* Day Label (X-Axis) */}
                      <div className={cn(
                        'mt-1 font-mono tabular-nums text-[11px] font-medium text-center transition-colors',
                        isActive ? 'text-app-action' : 'text-app-muted group-hover:text-app-text',
                      )}>
                        {formatDayLabel(d.day)}
                      </div>
                    </div>
                  )
                })}
              </div>
            </div>

            {/* Viewport-safe Portal Tooltip (escapes overflow-x-auto, zero layout shift) */}
            <FloatingTooltip open={tooltipData !== null} anchor={anchor} className="w-52">
              {tooltipData && (
                <>
                  <div className="flex items-center justify-between gap-2 border-b border-app-border/60 pb-1.5 font-bold">
                    <span className="font-mono tabular-nums text-app-text">{tooltipData.day}</span>
                    <span className="text-[10px] text-app-muted font-normal">(Perp Contract)</span>
                  </div>
                  <div className="mt-1.5 space-y-1 font-mono tabular-nums text-[11px]">
                    <div className="flex justify-between items-center gap-2 text-app-muted">
                      <span className="flex items-center gap-1.5">
                        <span className="h-2 w-2 rounded-full bg-app-success" />
                        Received:
                      </span>
                      <span className="font-semibold text-app-success">{formatUsdt(tooltipData.funding_received)}</span>
                    </div>
                    <div className="flex justify-between items-center gap-2 text-app-muted">
                      <span className="flex items-center gap-1.5">
                        <span className="h-2 w-2 rounded-full bg-app-danger" />
                        Paid:
                      </span>
                      <span className="font-semibold text-app-danger">{formatUsdt(tooltipData.funding_paid)}</span>
                    </div>
                    <div className="flex justify-between items-center gap-2 border-t border-app-border/40 pt-1 text-app-text font-bold">
                      <span className="font-medium text-app-muted">Net:</span>
                      <span className={cn(tooltipNet >= 0 ? 'text-app-success' : 'text-app-danger')}>
                        {tooltipData.funding_net !== null && tooltipNet > 0 ? '+' : ''}{formatUsdt(tooltipData.funding_net)}
                      </span>
                    </div>
                  </div>
                </>
              )}
            </FloatingTooltip>

            {/* Expandable Table for Detailed Auditing */}
            {sortedDays.length > 0 && (
              <details className="group mt-4 border-t border-app-border/60 pt-3">
                <summary className="cursor-pointer text-xs font-semibold text-app-muted hover:text-app-text flex items-center justify-between select-none">
                  <span>Detailed funding table by day ({sortedDays.length} days)</span>
                  <ChevronDown size={14} className="transition-transform group-open:rotate-180 text-app-muted" />
                </summary>
                <div className="mt-3 overflow-x-auto rounded-card border border-app-border">
                  <table className="w-full min-w-[500px] text-left text-xs">
                    <thead>
                      <tr className="border-b border-app-border bg-app-surface-muted/60 text-app-muted font-semibold">
                        <th className="p-2.5">Date</th>
                        <th className="p-2.5">Funding Received</th>
                        <th className="p-2.5">Funding Paid</th>
                        <th className="p-2.5">Net Funding</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-app-border/60 font-mono tabular-nums">
                      {sortedDays.map((d) => {
                        const net = Number(d.funding_net) || 0
                        return (
                          <tr
                            key={d.day}
                            onClick={() => selectTableRow(d.day)}
                            className={cn(
                              'cursor-pointer transition-colors',
                              activeKey === d.day ? 'bg-app-action/10' : 'hover:bg-app-surface-muted/30',
                            )}
                          >
                            <td className="p-2.5 font-bold text-app-text">{d.day}</td>
                            <td className="p-2.5 text-app-success font-medium">{formatUsdt(d.funding_received)}</td>
                            <td className="p-2.5 text-app-danger font-medium">{formatUsdt(d.funding_paid)}</td>
                            <td className={cn('p-2.5 font-bold', net >= 0 ? 'text-app-success' : 'text-app-danger')}>
                              {d.funding_net !== null && net > 0 ? '+' : ''}{formatUsdt(d.funding_net)}
                            </td>
                          </tr>
                        )
                      })}
                    </tbody>
                  </table>
                </div>
              </details>
            )}
          </div>
        )}
      </div>
    </Surface>
  )
}
