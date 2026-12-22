import { ArrowDownRight, ArrowUpRight, Info } from 'lucide-react'
import type { components } from '../../core/api/schema'
import { Badge } from '../../shared/components/Badge'
import { Button } from '../../shared/components/Button'
import { CopyableId } from '../../shared/components/CopyableId'
import { Dialog } from '../../shared/components/Dialog'
import { GlossaryTooltip } from '../../shared/components/GlossaryTooltip'
import { cn } from '../../shared/utils/cn'
import { formatFeeAmount, formatPairAmount, formatPrice } from '../../shared/utils/formatters'
import { parseAmount } from '../overview/parseAmount'
import { orderFailureLabel } from './failureReason'

export interface OrderDetailDrawerProps {
  open: boolean
  onClose: () => void
  order: components['schemas']['OrderViewOutput'] | null
  detail?: components['schemas']['OrderDetailOutput']
  isDetailLoading?: boolean
  detailError?: Error | null
  fills?: components['schemas']['FillViewOutput'][]
  fillsLoading?: boolean
  fillsError?: Error | null
  fillsHasNextPage?: boolean
  fillsFetchingNextPage?: boolean
  onNextFillsPage?: () => void
}

export function OrderDetailDrawer({
  open,
  onClose,
  order,
  detail,
  isDetailLoading,
  detailError,
  fills = [],
  fillsLoading,
  fillsError,
  fillsHasNextPage,
  fillsFetchingNextPage,
  onNextFillsPage,
}: OrderDetailDrawerProps) {
  if (!open || !order) return null

  const actual = detail?.order ?? order
  const isBuy = actual.side === 'BUY'
  const origNum = parseAmount(actual.amount)
  const filledNum = parseAmount(actual.recorded_filled_amount)
  const fillRatio = origNum !== null && origNum > 0 && filledNum !== null
    ? Math.min(1, Math.max(0, filledNum / origNum))
    : null
  const fillPct = fillRatio !== null ? Math.round(fillRatio * 100) : null

  return (
    <Dialog
      open={open}
      onClose={onClose}
      placement="right"
      className="max-w-lg"
      title={actual.pair}
      description="Order details and bot-recorded fill progress."
      closeLabel="Close order details"
      footer={(
        <Button variant="secondary" onClick={onClose}>
          Close Details
        </Button>
      )}
    >
      <div className="space-y-5">
        {/* Status Badges */}
        <div className="flex flex-wrap items-center gap-2">
          <Badge tone={isBuy ? 'success' : 'danger'} size="sm" className="gap-1 font-bold">
            {isBuy ? <ArrowUpRight size={13} aria-hidden="true" /> : <ArrowDownRight size={13} aria-hidden="true" />}
            <span>{order.side}</span>
          </Badge>
          <Badge size="sm" tone="neutral" className="uppercase">
            {actual.market}
          </Badge>
          <Badge
            size="sm"
            tone={
              actual.status === 'FILLED'
                ? 'success'
                : actual.status === 'CANCELED'
                  ? 'neutral'
                  : actual.status.toLowerCase().includes('fail')
                    ? 'danger'
                    : 'warning'
            }
          >
            {actual.status}
          </Badge>
          <span className="ml-auto font-mono text-sm font-bold tabular-nums text-app-text">
            @ {formatPrice(actual.price)}
          </span>
        </div>

        {(actual.failure_reason || actual.exchange_error_code) && (
          <dl className="space-y-2 rounded-card border border-app-border/70 bg-app-surface-muted/25 p-3.5 text-xs">
            {actual.failure_reason && (
              <div>
                <dt className="text-app-muted">Failure reason</dt>
                <dd className="mt-0.5 break-words font-semibold text-app-text">
                  {orderFailureLabel(actual.failure_reason)}
                </dd>
              </div>
            )}
            {actual.exchange_error_code && (
              <div>
                <dt className="text-app-muted">Exchange error code</dt>
                <dd className="mt-0.5 break-words font-mono text-app-text">{actual.exchange_error_code}</dd>
              </div>
            )}
          </dl>
        )}

        {/* Visual Fill Progress Card */}
        <div className="rounded-card border border-app-border/70 bg-app-bg p-4 space-y-3">
          <div className="flex items-baseline justify-between gap-2 text-xs">
            <span className="font-semibold text-app-text">Recorded fill progress</span>
            <span className="font-mono font-bold tabular-nums text-app-action">
              {fillPct !== null ? `${fillPct}%` : '—'}
            </span>
          </div>

          <div
            className="h-2.5 w-full overflow-hidden rounded-pill bg-app-surface-muted"
            role="progressbar"
            aria-label="Order fill progress"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={fillPct ?? 0}
          >
            <div
              className={cn(
                'h-full rounded-pill transition-[width] duration-300',
                fillRatio === 1 ? 'bg-app-success' : 'bg-app-action',
              )}
              style={{ width: fillRatio !== null ? `${fillRatio > 0 ? Math.max(3, fillRatio * 100) : 0}%` : '0%' }}
            />
          </div>

          <dl className="grid grid-cols-3 gap-2 border-t border-app-border/40 pt-3 text-xs">
            <div className="min-w-0">
              <dt className="text-2xs text-app-muted">Original</dt>
              <dd className="mt-0.5 break-words font-mono font-bold tabular-nums text-app-text">
                {formatPairAmount(actual.amount, actual.pair)}
              </dd>
            </div>
            <div className="min-w-0">
              <dt className="text-2xs text-app-muted">Filled</dt>
              <dd className="mt-0.5 break-words font-mono font-semibold tabular-nums text-app-success">
                {formatPairAmount(actual.recorded_filled_amount, actual.pair)}
              </dd>
            </div>
            <div className="min-w-0 text-right">
              <dt className="text-2xs text-app-muted">Remaining</dt>
              <dd className="mt-0.5 break-words font-mono font-bold tabular-nums text-app-text">
                {formatPairAmount(actual.recorded_remaining_amount, actual.pair)}
              </dd>
            </div>
          </dl>
        </div>

        {/* Order Identifiers & Timestamps */}
        <div className="space-y-2.5 rounded-card border border-app-border/70 bg-app-surface-muted/25 p-3.5 text-xs">
          <div className="flex items-center justify-between gap-2">
            <span className="shrink-0 text-app-muted">Internal Order ID</span>
            <CopyableId id={actual.id} copyLabel="Copy internal order ID" />
          </div>
          <div className="flex items-center justify-between gap-2">
            <span className="shrink-0 text-app-muted">Exchange Order ID</span>
            {actual.exchange_order_id ? (
              <CopyableId id={actual.exchange_order_id} copyLabel="Copy exchange order ID" />
            ) : (
              <code className="font-mono text-app-muted">Not received</code>
            )}
          </div>
          <div className="flex items-center justify-between gap-2 border-t border-app-border/40 pt-2">
            <span className="text-app-muted">Created</span>
            <span className="font-mono tabular-nums text-app-text">{new Date(actual.created_at).toLocaleString('en-US')}</span>
          </div>
          <div className="flex items-center justify-between gap-2">
            <span className="text-app-muted">Last updated</span>
            <span className="font-mono tabular-nums text-app-text">{new Date(actual.updated_at).toLocaleString('en-US')}</span>
          </div>
        </div>

        {/* Progress Basis Note */}
        <div className="flex items-start gap-2 rounded-button bg-app-surface-muted/40 p-3 text-xs leading-5 text-app-muted">
          <Info size={13} className="mt-0.5 shrink-0 text-app-muted/80" aria-hidden="true" />
          <div>
            <span className="inline-flex items-center gap-1">
              <span className="font-semibold text-app-text">Progress basis: </span>
              <span className="font-mono">{actual.progress_basis || 'recorded_fills_only'}</span>
              <GlossaryTooltip term="recorded_fills_only" iconSize={12} />
            </span>
            <p className="mt-0.5">
              Remaining amount is original amount minus bot-recorded fills; this does not confirm open amount on the exchange and may remain positive after cancellation.
            </p>
          </div>
        </div>

        {/* Vertical Stepper Timeline */}
        {isDetailLoading && <p role="status" className="text-xs text-app-muted">Loading detailed timeline…</p>}
        {detailError && <p role="alert" className="text-xs text-app-danger">Failed to load timeline. Recorded order data above remains available as historical data.</p>}
        {detail && detail.timeline.length > 0 && (
          <section aria-label="Order state timeline" className="space-y-2.5">
            <h4 className="text-xs font-bold uppercase tracking-wider text-app-muted">State timeline</h4>
            <ol aria-label="Order state history" className="relative space-y-3 border-l border-app-border pl-4 text-xs">
              {detail.timeline.map((item, idx) => {
                const isLast = idx === detail.timeline.length - 1
                return (
                  <li key={item.id} className="relative flex flex-wrap items-baseline justify-between gap-2">
                    <span
                      className={cn(
                        'absolute -left-[21px] top-1 h-2.5 w-2.5 rounded-full border-2 border-app-surface',
                        isLast ? 'bg-app-action' : 'bg-app-border',
                      )}
                      aria-hidden="true"
                    />
                    <span className={cn('font-semibold', isLast ? 'text-app-text' : 'text-app-muted')}>{item.status}</span>
                    <time className="font-mono text-2xs tabular-nums text-app-muted" dateTime={item.timestamp}>
                      {new Date(item.timestamp).toLocaleString('en-US')}
                    </time>
                  </li>
                )
              })}
              {detail.timeline_truncated && (
                <li className="text-2xs italic text-app-muted">Earlier timeline events exist beyond the page limit.</li>
              )}
            </ol>
          </section>
        )}

        {/* Linked Recorded Fills */}
        <section aria-label="Linked recorded fills" className="space-y-2.5 border-t border-app-border/60 pt-4">
          <div className="flex items-center justify-between">
            <h4 className="text-xs font-bold uppercase tracking-wider text-app-muted">Recorded fills</h4>
            {fills.length > 0 && (
              <span className="font-mono text-2xs tabular-nums text-app-muted">{fills.length} shown</span>
            )}
          </div>
          {fillsLoading ? (
            <p role="status" className="text-xs text-app-muted">Loading linked fills…</p>
          ) : fillsError ? (
            <p role="alert" className="text-xs text-app-danger">Failed to load fills; fill counts in order list are preserved separately.</p>
          ) : fills.length === 0 ? (
            <p className="text-xs text-app-muted">No recorded fills for this order.</p>
          ) : (
            <ul className="divide-y divide-app-border/40 rounded-card border border-app-border/60 bg-app-bg text-xs">
              {fills.map((fill) => (
                <li key={fill.id} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2.5">
                  <div className="min-w-0">
                    <span className="font-mono font-semibold tabular-nums text-app-text">
                      {fill.side} · {formatPairAmount(fill.amount, fill.pair)} @ {formatPrice(fill.price)}
                    </span>
                    <time className="block font-mono text-2xs tabular-nums text-app-muted" dateTime={fill.timestamp}>
                      {new Date(fill.timestamp).toLocaleString('en-US')}
                    </time>
                  </div>
                  <span
                    className="font-mono text-2xs tabular-nums text-app-muted"
                    title={
                      (fill.fee?.flat_fees ?? []).map((fee) => `${fee.amount} ${fee.token}`).join(', ') ||
                      (fill.fee_in_quote ? `${fill.fee_in_quote} ${fill.quote_currency ?? ''}`.trim() : undefined)
                    }
                  >
                    {(fill.fee?.flat_fees ?? []).length > 0
                      ? (fill.fee?.flat_fees ?? []).map((fee) => formatFeeAmount(fee.amount, fee.token)).join(', ')
                      : fill.fee_in_quote !== null
                        ? formatFeeAmount(fill.fee_in_quote, fill.quote_currency ?? undefined)
                        : '—'}
                  </span>
                </li>
              ))}
            </ul>
          )}
          {fillsHasNextPage && onNextFillsPage && (
            <Button size="sm" variant="secondary" disabled={fillsFetchingNextPage} onClick={onNextFillsPage}>
              {fillsFetchingNextPage ? 'Loading…' : 'Load more fills'}
            </Button>
          )}
        </section>
      </div>
    </Dialog>
  )
}
