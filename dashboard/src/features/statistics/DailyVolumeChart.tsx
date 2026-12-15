import { BarChart3, ChevronDown } from 'lucide-react'
import type { ReportingSeries } from '../reporting/series'
import { FloatingTooltip } from '../../shared/components/FloatingTooltip'
import { Surface } from '../../shared/components/Surface'
import { formatUsdt } from '../../shared/utils/formatters'
import { cn } from '../../shared/utils/cn'
import { useChartInspection } from './useChartInspection'

export interface DailyVolumeChartProps {
  series: ReportingSeries
  isLoading?: boolean
}

function formatCompactNumber(val: number): string {
  if (val >= 1_000_000) {
    const m = val / 1_000_000
    return `${m >= 10 ? Math.round(m) : m.toFixed(1).replace(/\.0$/, '')}M`
  }
  if (val >= 1_000) {
    const k = val / 1_000
    return `${k >= 10 ? Math.round(k) : k.toFixed(1).replace(/\.0$/, '')}K`
  }
  if (val > 0 && val < 10) {
    return val.toFixed(1)
  }
  return Math.round(val).toString()
}

function formatDayLabel(dayStr: string): string {
  const parts = dayStr.split('-')
  if (parts.length === 3) {
    return `${parts[2]}/${parts[1]}`
  }
  return dayStr
}

export function DailyVolumeChart({ series, isLoading }: DailyVolumeChartProps) {
  const {
    containerRef,
    tooltipKey,
    activeKey,
    pinnedKey,
    anchor,
    getItemHandlers,
    selectTableRow,
  } = useChartInspection()

  // Numeric values are chart geometry only. Labels keep the authoritative decimals.
  const dayMap = new Map(series.map((row) => [row.day, {
    buy: Number(row.buy) || 0, sell: Number(row.sell) || 0, total: Number(row.total) || 0,
    rawBuy: row.buy, rawSell: row.sell, rawTotal: row.total, fills: row.fills,
    known: row.total !== null && Number.isFinite(Number(row.total)),
  }]))
  const sortedDays = Array.from(dayMap.entries()).sort(([a], [b]) => a.localeCompare(b))
  const maxTotal = Math.max(...sortedDays.map(([, v]) => v.total), 1)
  const tooltipData = tooltipKey ? dayMap.get(tooltipKey) ?? null : null

  return (
    <Surface className="p-5 md:p-6">
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-app-border/80 pb-3">
        <div className="flex items-center gap-2">
          <BarChart3 size={18} className="text-app-action" />
          <h3 className="font-heavy text-base font-bold text-app-text">
            Daily Trading Volume Chart
          </h3>
        </div>
        <div className="flex items-center gap-3 text-[11px] text-app-muted">
          <span className="flex items-center gap-1">
            <span className="h-2.5 w-2.5 rounded-sm bg-app-success" /> Buy Volume
          </span>
          <span className="flex items-center gap-1">
            <span className="h-2.5 w-2.5 rounded-sm bg-app-danger" /> Sell Volume
          </span>
          <span>· Unit: USDT</span>
        </div>
      </div>

      <div className="mt-5">
        {isLoading ? (
          <div className="p-8 text-center text-xs text-app-muted">Loading volume chart...</div>
        ) : sortedDays.length === 0 ? (
          <div className="p-8 text-center text-xs text-app-muted">
            No volume data for the selected date range.
          </div>
        ) : (
          <div ref={containerRef}>
            {/* Vertical Stacked Bar Chart Area */}
            <div className="relative h-64 sm:h-72 w-full pt-6 pb-2">
              {/* Background Reference Grid Lines */}
              <div className="absolute inset-x-0 bottom-6 top-8 flex flex-col justify-between pointer-events-none" aria-hidden="true">
                <div className="border-b border-dashed border-app-border/50 w-full" />
                <div className="border-b border-dashed border-app-border/50 w-full" />
                <div className="border-b border-dashed border-app-border/50 w-full" />
                <div className="border-b border-app-border w-full" />
              </div>

              {/* Columns Container */}
              <div className="relative h-full flex items-end justify-between sm:justify-around gap-2 sm:gap-4 overflow-x-auto min-w-full px-2 pb-6">
                {sortedDays.map(([day, val]) => {
                  const isActive = activeKey === day
                  const isPinned = pinnedKey === day

                  const totalHeightPct = maxTotal > 0 ? (val.total / maxTotal) * 100 : 0
                  const sellRatio = val.total > 0 ? val.sell / val.total : 0
                  const buyRatio = val.total > 0 ? val.buy / val.total : 0

                  const sellHeightPct = sellRatio * 100
                  const buyHeightPct = buyRatio * 100

                  return (
                    <div
                      key={day}
                      {...getItemHandlers(day)}
                      className={cn(
                        'relative flex flex-col items-center flex-1 max-w-[84px] min-w-[52px] h-full justify-end rounded-md px-1 cursor-pointer group select-none transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action',
                        isActive ? 'bg-app-surface-muted/45' : 'hover:bg-app-surface-muted/25',
                      )}
                      role="button"
                      tabIndex={0}
                      aria-pressed={isPinned}
                      aria-label={`Volume for ${day}: Total ${formatUsdt(val.rawTotal)}, Buy ${formatUsdt(val.rawBuy)}, Sell ${formatUsdt(val.rawSell)}`}
                    >
                      {/* Top Total Label */}
                      <div className={cn(
                        'mb-1.5 font-mono tabular-nums text-[11px] font-bold text-center transition-colors truncate px-0.5',
                        isActive ? 'text-app-action' : 'text-app-text',
                      )}>
                        {val.total > 0 ? formatCompactNumber(val.total) : '0'}
                      </div>

                      {/* Stacked Vertical Column Bar */}
                      <div
                        className={cn(
                          'relative w-full rounded-t-md overflow-hidden flex flex-col justify-end transition-[border-color,filter] duration-150 border shadow-xs',
                          isActive ? 'border-app-action brightness-105' : 'border-app-border/40 group-hover:border-app-action/60',
                        )}
                        style={{
                          height: `${Math.max(val.total > 0 ? 14 : 4, totalHeightPct)}%`,
                        }}
                      >
                        {/* Sell Segment (Top, Rose) */}
                        {val.sell > 0 && (
                          <div
                            className="w-full bg-app-danger transition-colors flex items-center justify-center overflow-hidden"
                            style={{ height: `${sellHeightPct}%` }}
                          >
                            {sellHeightPct >= 22 && val.total > 0 && (
                              <span className="font-mono tabular-nums text-[10px] font-bold text-white tracking-tight drop-shadow-xs px-0.5 select-none truncate">
                                {formatCompactNumber(val.sell)}
                              </span>
                            )}
                          </div>
                        )}

                        {/* Buy Segment (Bottom, Emerald) */}
                        {val.buy > 0 && (
                          <div
                            className="w-full bg-app-success transition-colors flex items-center justify-center overflow-hidden"
                            style={{ height: `${buyHeightPct}%` }}
                          >
                            {buyHeightPct >= 22 && val.total > 0 && (
                              <span className="font-mono tabular-nums text-[10px] font-bold text-white tracking-tight drop-shadow-xs px-0.5 select-none truncate">
                                {formatCompactNumber(val.buy)}
                              </span>
                            )}
                          </div>
                        )}
                      </div>

                      {/* Day Label (X-Axis) */}
                      <div className={cn(
                        'mt-2 font-mono tabular-nums text-[11px] font-medium text-center transition-colors select-none',
                        isActive ? 'text-app-action' : 'text-app-muted group-hover:text-app-text',
                      )}>
                        {formatDayLabel(day)}
                      </div>
                    </div>
                  )
                })}
              </div>
            </div>

            {/* Viewport-safe Portal Tooltip (escapes overflow-x-auto, zero layout shift) */}
            <FloatingTooltip open={tooltipKey !== null && tooltipData !== null} anchor={anchor} className="w-56">
              {tooltipKey && tooltipData && (
                <>
                  <div className="flex items-center justify-between gap-2 border-b border-app-border/60 pb-1.5 font-bold">
                    <span className="font-mono tabular-nums text-app-text">{tooltipKey}</span>
                    <span className="font-mono tabular-nums text-[10px] text-app-muted font-normal">
                      {tooltipData.fills !== null && tooltipData.fills !== undefined ? `(${tooltipData.fills} fills)` : ''}
                    </span>
                  </div>
                  <div className="mt-1.5 space-y-1 font-mono tabular-nums text-[11px]">
                    <div className="flex justify-between items-center gap-2 text-app-muted">
                      <span className="flex items-center gap-1.5">
                        <span className="h-2 w-2 rounded-full bg-app-success" />
                        Buy:
                      </span>
                      <span className="font-semibold text-app-success">
                        {formatUsdt(tooltipData.rawBuy)}
                        {tooltipData.total > 0 && (
                          <span className="text-[10px] text-app-muted font-normal ml-1">
                            ({((tooltipData.buy / tooltipData.total) * 100).toFixed(1)}%)
                          </span>
                        )}
                      </span>
                    </div>
                    <div className="flex justify-between items-center gap-2 text-app-muted">
                      <span className="flex items-center gap-1.5">
                        <span className="h-2 w-2 rounded-full bg-app-danger" />
                        Sell:
                      </span>
                      <span className="font-semibold text-app-danger">
                        {formatUsdt(tooltipData.rawSell)}
                        {tooltipData.total > 0 && (
                          <span className="text-[10px] text-app-muted font-normal ml-1">
                            ({((tooltipData.sell / tooltipData.total) * 100).toFixed(1)}%)
                          </span>
                        )}
                      </span>
                    </div>
                    <div className="flex justify-between items-center gap-2 border-t border-app-border/40 pt-1 text-app-text font-bold">
                      <span className="font-medium text-app-muted">Total:</span>
                      <span>{formatUsdt(tooltipData.rawTotal)}</span>
                    </div>
                  </div>
                </>
              )}
            </FloatingTooltip>

            {/* Expandable Table for Exact Inspection & Copying */}
            {sortedDays.length > 0 && (
              <details className="group mt-4 border-t border-app-border/60 pt-3">
                <summary className="cursor-pointer text-xs font-semibold text-app-muted hover:text-app-text flex items-center justify-between select-none">
                  <span>Detailed metrics table ({sortedDays.length} days)</span>
                  <ChevronDown size={14} className="transition-transform group-open:rotate-180 text-app-muted" />
                </summary>
                <div className="mt-3 overflow-x-auto rounded-card border border-app-border">
                  <table className="w-full min-w-[560px] text-left text-xs">
                    <thead>
                      <tr className="border-b border-app-border bg-app-surface-muted/60 text-app-muted font-semibold">
                        <th className="p-2.5">Date</th>
                        <th className="p-2.5">Buy Volume</th>
                        <th className="p-2.5">Sell Volume</th>
                        <th className="p-2.5">Total Volume</th>
                        <th className="p-2.5">Buy / Sell Ratio</th>
                        <th className="p-2.5">Fills</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-app-border/60 font-mono tabular-nums">
                      {sortedDays.map(([day, val]) => (
                        <tr
                          key={day}
                          onClick={() => selectTableRow(day)}
                          className={cn(
                            'cursor-pointer transition-colors',
                            activeKey === day ? 'bg-app-action/10' : 'hover:bg-app-surface-muted/30',
                          )}
                        >
                          <td className="p-2.5 font-bold text-app-text">{day}</td>
                          <td className="p-2.5 text-app-success font-medium">{formatUsdt(val.rawBuy)}</td>
                          <td className="p-2.5 text-app-danger font-medium">{formatUsdt(val.rawSell)}</td>
                          <td className="p-2.5 font-bold text-app-text">{formatUsdt(val.rawTotal)}</td>
                          <td className="p-2.5 text-app-muted">
                            {val.total > 0
                              ? `${((val.buy / val.total) * 100).toFixed(1)}% / ${((val.sell / val.total) * 100).toFixed(1)}%`
                              : '—'}
                          </td>
                          <td className="p-2.5 text-app-muted">{val.fills}</td>
                        </tr>
                      ))}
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
