import { useState } from 'react'
import { Clock, Globe } from 'lucide-react'
import { useReportingController } from '../features/reporting/useReportingController'
import { reportingRangeForPreset, type ReportingPreset } from '../features/reporting/rangePresets'
import { ControllerPerformanceView } from '../features/statistics/ControllerPerformanceView'
import { DailyBalancesChart } from '../features/statistics/DailyBalancesChart'
import { DailyFundingChart } from '../features/statistics/DailyFundingChart'
import { DailyRangeFilterBar } from '../features/statistics/DailyRangeFilterBar'
import { DailySummaryMetrics } from '../features/statistics/DailySummaryMetrics'
import { DailyVolumeChart } from '../features/statistics/DailyVolumeChart'
import { Badge } from '../shared/components/Badge'
import { Banner } from '../shared/components/Banner'
import { MotionPage } from '../shared/motion/MotionPage'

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
  const isLoading = report.presentation === 'loading'
  const isStale = report.presentation === 'updating'
  const isFresh = report.presentation === 'available'
  const formattedObserved = report.observedAt && Number.isFinite(Date.parse(report.observedAt))
    ? new Date(report.observedAt).toLocaleTimeString('en-GB')
    : report.observedAt

  return (
    <MotionPage>
      <div className="mx-auto w-full max-w-[1536px] px-4 pb-16 pt-4 sm:px-6 sm:pt-6 md:px-8 lg:px-10">
        <h1 className="mb-5 font-heavy text-2xl font-bold tracking-tight text-app-text md:text-3xl">Daily Statistics</h1>

        <section aria-labelledby="daily-trading-report" className="min-w-0 space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <h2 id="daily-trading-report" className="text-lg font-bold text-app-text">Daily trading report</h2>
            <div className="flex flex-wrap items-center gap-2">
              <Badge
                tone={isFresh ? 'success' : isStale ? 'warning' : 'neutral'}
                size="sm"
                className="gap-1.5 font-mono tabular-nums"
                title={report.observedAt ? `Observed at ${report.observedAt} (${report.presentation})` : `Status: ${report.presentation}`}
              >
                <span className="h-1.5 w-1.5 rounded-full bg-current" aria-hidden="true" />
                <span>
                  {isLoading
                    ? 'Loading statistics…'
                    : isFresh && formattedObserved
                      ? `Live · ${formattedObserved}`
                      : isStale
                        ? `Updating${report.retryAfterSeconds !== null ? ` · retry after ${report.retryAfterSeconds} seconds` : ''}`
                        : formattedObserved
                          ? `Observed · ${formattedObserved}`
                          : 'Awaiting data'}
                </span>
              </Badge>
              <Badge tone="neutral" size="sm" className="gap-1">
                <Globe size={12} aria-hidden="true" />
                <span>
                  Reporting timezone: {report.reportingTimezone ?? (isLoading ? 'Loading…' : 'Unverified')}
                </span>
              </Badge>
            </div>
          </div>

          {!report.validation.valid && <p role="alert" className="mb-4 text-sm text-app-danger">Invalid date range: {report.validation.reason}</p>}
          {report.daily.error && <p role="alert" className="mb-4 text-sm text-app-danger">Could not load the report. {report.daily.error.message}</p>}
          {/* Stale notice if updating */}
          {isStale && (
            <Banner
              variant="warning"
              size="sm"
              icon={Clock}
              title="Statistics updating:"
              description="The server is re-aggregating historical data from the database. The data shown below is the latest valid cached copy."
              className="mb-6"
            />
          )}

          {/* Date Filter Bar */}
          <DailyRangeFilterBar
            preset={preset}
            fromDay={fromDay}
            toDay={toDay}
            reportingTimezone={report.reportingTimezone}
            reportRange={data ? { startDay: data.start_day, endDay: data.end_day } : null}
            refreshing={report.daily.refreshing}
            onSelectPreset={(days) => {
              setPreset(days)
              setFromDay('')
              setToDay('')
            }}
            onApplyCustomRange={({ from, to }) => {
              setFromDay(from)
              setToDay(to)
              setPreset('custom')
            }}
          />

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
