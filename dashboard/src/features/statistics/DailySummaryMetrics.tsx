import type { summarizeReporting } from '../reporting/series'
import { Surface } from '../../shared/components/Surface'
import { sumDecimalStrings } from '../../shared/utils/decimal'
import { formatPercentage, formatPrice, formatUsdt } from '../../shared/utils/formatters'

export interface DailySummaryMetricsProps { summary: ReturnType<typeof summarizeReporting>; isLoading?: boolean }

export function DailySummaryMetrics({ summary, isLoading }: DailySummaryMetricsProps) {
  const volume = sumDecimalStrings([summary.buy, summary.sell])

  return (
    <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
      <Surface className="min-w-0 space-y-2 p-4">
        <h3 className="text-2xs font-medium uppercase tracking-wider text-app-muted">Recorded trading volume</h3>
        <p className="break-words font-mono text-xl font-bold tabular-nums sm:text-2xl" title={volume ?? undefined}>
          {isLoading ? 'Loading…' : formatUsdt(volume)}
        </p>
        <dl className="space-y-1 text-xs text-app-muted">
          <div className="flex flex-wrap justify-between gap-x-2">
            <dt>Buy</dt><dd className="break-words font-mono tabular-nums text-app-text" title={summary.buy ?? undefined}>{formatUsdt(summary.buy)}</dd>
          </div>
          <div className="flex flex-wrap justify-between gap-x-2">
            <dt>Sell</dt><dd className="break-words font-mono tabular-nums text-app-text" title={summary.sell ?? undefined}>{formatUsdt(summary.sell)}</dd>
          </div>
        </dl>
      </Surface>
      <Surface className="min-w-0 space-y-2 p-4">
        <h3 className="text-2xs font-medium uppercase tracking-wider text-app-muted">Recorded fills</h3>
        <p className="font-mono text-xl font-bold tabular-nums sm:text-2xl">{summary.fillCount?.toLocaleString() ?? '—'}</p>
        <p className="text-xs text-app-muted">{formatPercentage(summary.conversionFraction)} of recorded fills converted</p>
      </Surface>
      <Surface className="min-w-0 space-y-2 p-4">
        <h3 className="text-2xs font-medium uppercase tracking-wider text-app-muted">Fees by currency</h3>
        {summary.fees.length === 0 ? <p className="font-mono text-xl font-bold tabular-nums sm:text-2xl">—</p> : summary.fees.map((fee) => (
          <p key={fee.currency} className="break-words text-xs tabular-nums">
            <span className="font-semibold">{fee.currency}</span> · Paid {formatPrice(fee.paid)} · Rebates {formatPrice(fee.rebates)}
          </p>
        ))}
      </Surface>
      <Surface className="min-w-0 space-y-2 p-4">
        <h3 className="text-2xs font-medium uppercase tracking-wider text-app-muted">Perpetual funding</h3>
        <dl className="space-y-1 text-xs text-app-muted">
          <div className="flex flex-wrap justify-between gap-x-2">
            <dt>Received</dt><dd className="break-words font-mono tabular-nums text-app-text" title={summary.fundingReceived ?? undefined}>{formatUsdt(summary.fundingReceived)}</dd>
          </div>
          <div className="flex flex-wrap justify-between gap-x-2">
            <dt>Paid</dt><dd className="break-words font-mono tabular-nums text-app-text" title={summary.fundingPaid ?? undefined}>{formatUsdt(summary.fundingPaid)}</dd>
          </div>
        </dl>
        <p className="text-xs text-app-muted">Entries without a settlement basis remain unknown.</p>
      </Surface>
    </div>
  )
}
