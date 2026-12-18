import type { summarizeReporting } from '../reporting/series'
import { Surface } from '../../shared/components/Surface'
import { sumDecimalStrings } from '../../shared/utils/decimal'
import { formatPercentage, formatPrice, formatUsdt } from '../../shared/utils/formatters'
import { parseAmount } from '../overview/parseAmount'

export interface DailySummaryMetricsProps { summary: ReturnType<typeof summarizeReporting>; isLoading?: boolean }

function RatioSplitBar({
  left,
  right,
  leftLabel,
  rightLabel,
  ariaLabel,
}: {
  left: number
  right: number
  leftLabel: string
  rightLabel: string
  ariaLabel: string
}) {
  const total = left + right
  if (total <= 0) return null
  const leftPct = (left / total) * 100
  const rightPct = 100 - leftPct
  return (
    <div
      className="flex h-2 w-full overflow-hidden rounded-pill bg-app-surface-muted"
      role="img"
      aria-label={ariaLabel}
      title={`${leftLabel}: ${leftPct.toFixed(1)}% · ${rightLabel}: ${rightPct.toFixed(1)}%`}
    >
      {leftPct > 0 && <div className="h-full bg-app-success/85 transition-[width] duration-300" style={{ width: `${leftPct}%` }} />}
      {rightPct > 0 && <div className="h-full bg-app-danger/85 transition-[width] duration-300" style={{ width: `${rightPct}%` }} />}
    </div>
  )
}

export function DailySummaryMetrics({ summary, isLoading }: DailySummaryMetricsProps) {
  const volume = sumDecimalStrings([summary.buy, summary.sell])
  const buyNum = Math.max(0, parseAmount(summary.buy) ?? 0)
  const sellNum = Math.max(0, parseAmount(summary.sell) ?? 0)
  const hasVolumeSplit = buyNum + sellNum > 0

  const receivedNum = Math.max(0, parseAmount(summary.fundingReceived) ?? 0)
  const paidNum = Math.max(0, parseAmount(summary.fundingPaid) ?? 0)
  const hasFundingSplit = receivedNum + paidNum > 0

  const conversionPct = summary.conversionFraction !== null && Number.isFinite(summary.conversionFraction)
    ? Math.min(100, Math.max(0, summary.conversionFraction * 100))
    : null

  return (
    <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
      <Surface className="flex min-w-0 flex-col justify-between space-y-2.5 p-4">
        <div className="space-y-2">
          <h3 className="text-2xs font-semibold uppercase tracking-wider text-app-muted">Recorded trading volume</h3>
          <p className="break-words font-mono text-xl font-bold tabular-nums sm:text-2xl" title={volume ?? undefined}>
            {isLoading ? 'Loading…' : formatUsdt(volume)}
          </p>
        </div>

        <div className="space-y-2">
          {hasVolumeSplit && (
            <RatioSplitBar
              left={buyNum}
              right={sellNum}
              leftLabel="Buy"
              rightLabel="Sell"
              ariaLabel={`Buy vs Sell volume split: ${Math.round((buyNum / (buyNum + sellNum)) * 100)}% buy, ${Math.round((sellNum / (buyNum + sellNum)) * 100)}% sell`}
            />
          )}
          <dl className="space-y-1 text-xs text-app-muted">
            <div className="flex flex-wrap justify-between gap-x-2">
              <dt className="inline-flex items-center gap-1.5">
                <span className="h-2 w-2 rounded-full bg-app-success" aria-hidden="true" />
                Buy
              </dt>
              <dd className="break-words font-mono tabular-nums text-app-text" title={summary.buy ?? undefined}>{formatUsdt(summary.buy)}</dd>
            </div>
            <div className="flex flex-wrap justify-between gap-x-2">
              <dt className="inline-flex items-center gap-1.5">
                <span className="h-2 w-2 rounded-full bg-app-danger" aria-hidden="true" />
                Sell
              </dt>
              <dd className="break-words font-mono tabular-nums text-app-text" title={summary.sell ?? undefined}>{formatUsdt(summary.sell)}</dd>
            </div>
          </dl>
        </div>
      </Surface>

      <Surface className="flex min-w-0 flex-col justify-between space-y-2.5 p-4">
        <div className="space-y-2">
          <h3 className="text-2xs font-semibold uppercase tracking-wider text-app-muted">Recorded fills</h3>
          <p className="font-mono text-xl font-bold tabular-nums sm:text-2xl">{summary.fillCount?.toLocaleString() ?? '—'}</p>
        </div>
        <div className="space-y-1.5">
          {conversionPct !== null && (
            <div className="h-2 w-full overflow-hidden rounded-pill bg-app-surface-muted" aria-hidden="true">
              <div className="h-full rounded-pill bg-app-action transition-[width] duration-300" style={{ width: `${conversionPct}%` }} />
            </div>
          )}
          <p className="text-xs text-app-muted">{formatPercentage(summary.conversionFraction)} of recorded fills converted</p>
        </div>
      </Surface>

      <Surface className="flex min-w-0 flex-col justify-between space-y-2.5 p-4">
        <h3 className="text-2xs font-semibold uppercase tracking-wider text-app-muted">Fees by currency</h3>
        <div className="space-y-1.5">
          {summary.fees.length === 0 ? (
            <p className="font-mono text-xl font-bold tabular-nums sm:text-2xl">—</p>
          ) : summary.fees.map((fee) => (
            <div key={fee.currency} className="rounded-button border border-app-border/50 bg-app-surface-muted/25 px-2.5 py-1.5 text-xs tabular-nums">
              <span className="font-semibold text-app-text">{fee.currency}</span>
              <span className="text-app-muted"> · Paid </span>
              <span className="font-mono text-app-text">{formatPrice(fee.paid)}</span>
              <span className="text-app-muted"> · Rebates </span>
              <span className="font-mono text-app-text">{formatPrice(fee.rebates)}</span>
            </div>
          ))}
        </div>
      </Surface>

      <Surface className="flex min-w-0 flex-col justify-between space-y-2.5 p-4">
        <div className="space-y-2">
          <h3 className="text-2xs font-semibold uppercase tracking-wider text-app-muted">Perpetual funding</h3>
          {hasFundingSplit && (
            <RatioSplitBar
              left={receivedNum}
              right={paidNum}
              leftLabel="Received"
              rightLabel="Paid"
              ariaLabel={`Funding received vs paid split`}
            />
          )}
          <dl className="space-y-1 text-xs text-app-muted">
            <div className="flex flex-wrap justify-between gap-x-2">
              <dt className="inline-flex items-center gap-1.5">
                <span className="h-2 w-2 rounded-full bg-app-success" aria-hidden="true" />
                Received
              </dt>
              <dd className="break-words font-mono tabular-nums text-app-text" title={summary.fundingReceived ?? undefined}>{formatUsdt(summary.fundingReceived)}</dd>
            </div>
            <div className="flex flex-wrap justify-between gap-x-2">
              <dt className="inline-flex items-center gap-1.5">
                <span className="h-2 w-2 rounded-full bg-app-danger" aria-hidden="true" />
                Paid
              </dt>
              <dd className="break-words font-mono tabular-nums text-app-text" title={summary.fundingPaid ?? undefined}>{formatUsdt(summary.fundingPaid)}</dd>
            </div>
          </dl>
        </div>
        <p className="text-2xs text-app-muted">Entries without a settlement basis remain unknown.</p>
      </Surface>
    </div>
  )
}
