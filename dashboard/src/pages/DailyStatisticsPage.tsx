import { useState } from 'react'
import { Calendar, Clock, Globe } from 'lucide-react'
import { useReportingController } from '../features/reporting/useReportingController'
import { REPORTING_PRESETS, reportingRangeForPreset, type ReportingPreset } from '../features/reporting/rangePresets'
import { ControllerPerformanceView } from '../features/statistics/ControllerPerformanceView'
import { DailyBalancesChart } from '../features/statistics/DailyBalancesChart'
import { DailyFundingChart } from '../features/statistics/DailyFundingChart'
import { DailySummaryMetrics } from '../features/statistics/DailySummaryMetrics'
import { DailyVolumeChart } from '../features/statistics/DailyVolumeChart'
import { Badge } from '../shared/components/Badge'
import { MotionPage } from '../shared/motion/MotionPage'
import { cn } from '../shared/utils/cn'

export function DailyStatisticsPage() {
  // Default preset (7 days) sends no range so the server's reporting-timezone default stays authoritative.
  const [preset, setPreset] = useState<ReportingPreset>(7)
  const [fromDay, setFromDay] = useState('')
  const [toDay, setToDay] = useState('')
  // Presets above seven days are computed in the server's reporting timezone once observed.
  const [reportingTimezone, setReportingTimezone] = useState<string | null>(null)
  const customRange = { ...(fromDay ? { from: fromDay } : {}), ...(toDay ? { to: toDay } : {}) }
  const report = useReportingController(reportingRangeForPreset(preset, customRange, reportingTimezone), { includePerformance: true })
  if (report.reportingTimezone !== null && report.reportingTimezone !== reportingTimezone) {
    setReportingTimezone(report.reportingTimezone)
  }
  const data = report.daily.data
  const balances = data?.balances ?? []
  const isStale = report.presentation === 'updating'

  return (
    <MotionPage>
      <div className="mx-auto w-full max-w-[1536px] px-4 pb-16 pt-4 sm:px-6 sm:pt-6 md:px-8 lg:px-10">
        <h1 className="mb-5 font-heavy text-2xl font-bold tracking-tight text-app-text md:text-3xl">Daily Statistics</h1>

        <section aria-labelledby="daily-trading-report" className="min-w-0 space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <h2 id="daily-trading-report" className="text-lg font-bold text-app-text">Daily trading report</h2>
            <Badge tone="neutral" className="gap-1 text-xs">
              <Globe size={13} aria-hidden="true" />
              <span>Reporting timezone: {report.reportingTimezone ?? 'Unverified'}</span>
            </Badge>
          </div>

          {!report.validation.valid && <p role="alert" className="mb-4 text-sm text-app-danger">Invalid date range: {report.validation.reason}</p>}
          {report.daily.error && <p role="alert" className="mb-4 text-sm text-app-danger">Could not load the report. {report.daily.error.message}</p>}
          <p className="mb-3 text-xs text-app-muted">Observed: {report.observedAt ?? 'None yet'} · retry after {report.retryAfterSeconds ?? '—'} seconds · {report.presentation}</p>
          {/* Stale notice if updating */}
          {isStale && (
            <div className="mb-6 rounded-card border border-app-warning/30 bg-app-warning/10 p-3.5 text-xs text-app-warning flex items-start gap-2.5">
              <Clock size={16} aria-hidden="true" className="mt-0.5 shrink-0" />
              <div>
                <strong>Statistics updating:</strong>
                <p className="mt-0.5 text-app-text">
                  The server is re-aggregating historical data from the database. The data shown below is the latest valid cached copy.
                </p>
              </div>
            </div>
          )}

          {/* Date Filter Bar */}
          <div className="flex flex-wrap items-center justify-between gap-3 rounded-card border border-app-border bg-app-surface p-3 text-xs">
            <div className="flex flex-wrap items-center gap-3">
              <span className="flex items-center gap-1.5 font-semibold text-app-muted">
                <Calendar size={14} aria-hidden="true" />
                <span>Time range:</span>
              </span>

              <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Quick range presets">
                {REPORTING_PRESETS.map(({ days, label }) => (
                  <button
                    key={days}
                    type="button"
                    aria-pressed={preset === days}
                    onClick={() => { setPreset(days); setFromDay(''); setToDay('') }}
                    className={cn(
                      'min-h-9 rounded-button border px-2 text-sm transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action',
                      preset === days
                        ? 'border-app-action bg-app-action/10 font-semibold text-app-action'
                        : 'border-app-border bg-app-surface text-app-muted hover:border-app-action/50 hover:text-app-text',
                    )}
                  >
                    {label}
                  </button>
                ))}
                <button
                  type="button"
                  aria-pressed={preset === 'custom'}
                  onClick={() => setPreset('custom')}
                  className={cn(
                    'min-h-9 rounded-button border px-2 text-sm transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action',
                    preset === 'custom'
                      ? 'border-app-action bg-app-action/10 font-semibold text-app-action'
                      : 'border-app-border bg-app-surface text-app-muted hover:border-app-action/50 hover:text-app-text',
                  )}
                >
                  Custom
                </button>
              </div>

              <div className="flex items-center gap-2">
                <label htmlFor="from-day" className="text-app-muted">From day (Inclusive):</label>
                <input
                  id="from-day"
                  type="date"
                  value={fromDay}
                  onChange={(e) => { setFromDay(e.target.value); setPreset('custom') }}
                  className="rounded-button border border-app-border bg-app-surface px-2.5 py-1 text-xs text-app-text focus:border-app-action focus:outline-none"
                />
              </div>

              <div className="flex items-center gap-2">
                <label htmlFor="to-day" className="text-app-muted">To day (Exclusive):</label>
                <input
                  id="to-day"
                  type="date"
                  value={toDay}
                  onChange={(e) => { setToDay(e.target.value); setPreset('custom') }}
                  className="rounded-button border border-app-border bg-app-surface px-2.5 py-1 text-xs text-app-text focus:border-app-action focus:outline-none"
                />
              </div>
            </div>

            <div className="text-xs text-app-muted">
              {report.daily.refreshing ? 'Updating statistics...' : data && (
                <span>Report range: {data.start_day} to {data.end_day} (exclusive)</span>
              )}
            </div>
          </div>

          <DailySummaryMetrics summary={report.summary} isLoading={report.daily.phase === 'loading'} />
          <div className="grid min-w-0 gap-4 xl:grid-cols-[minmax(0,7fr)_minmax(0,5fr)]">
            <DailyVolumeChart series={report.series} isLoading={report.daily.phase === 'loading'} />
            <DailyFundingChart series={report.series} isLoading={report.daily.phase === 'loading'} />
          </div>
          <DailyBalancesChart balances={balances} isLoading={report.daily.phase === 'loading'} />
        </section>

        <section aria-label="Lifetime controller report" className="mt-7 border-t border-app-border pt-6">
          <ControllerPerformanceView model={report.performancePanel} onRefresh={() => { void report.refreshPerformance() }} />
        </section>
      </div>
    </MotionPage>
  )
}
