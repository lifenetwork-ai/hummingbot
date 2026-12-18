import { ArrowUpRight } from 'lucide-react'
import { Badge } from '../../shared/components/Badge'
import { Dialog } from '../../shared/components/Dialog'
import { formatAmount, formatAssetAmount, formatPrice, pairAssets } from '../../shared/utils/formatters'
import type { OverviewModel } from './model'
import type { LiquidityMarketView } from './supplement'

type WorkingOrder = NonNullable<OverviewModel['markets'][number]['workingOrders']>[number]

export type QuoteDetailsDialogProps = {
  open: boolean
  onClose: () => void
  market: LiquidityMarketView | null
  orders: OverviewModel['markets'][number]['workingOrders']
  observedAt: string | null
  onOpenOrders?: (market: 'spot' | 'perpetual') => void
}

function formatObservedAt(value: string | null) {
  if (!value) return '—'
  const timestamp = Date.parse(value)
  return Number.isFinite(timestamp) ? new Date(timestamp).toLocaleString() : '—'
}

function QuoteSummary({ market }: { market: LiquidityMarketView }) {
  const target = market.spreadTargetBps === null ? '—' : `${formatAmount(market.spreadTargetBps, 2)} bps target`
  return (
    <dl className="grid gap-3 rounded-card border border-app-border p-3 sm:grid-cols-3 sm:p-4">
      <div>
        <dt className="text-xs text-app-muted">Best Bid</dt>
        <dd className="mt-1 font-mono text-sm font-semibold tabular-nums text-app-text">
          {market.bestBid === null ? '—' : formatPrice(market.bestBid)}
        </dd>
      </div>
      <div>
        <dt className="text-xs text-app-muted">Own spread</dt>
        <dd className="mt-1 font-mono text-sm font-semibold tabular-nums text-app-text">
          {market.spreadActualBps === null ? '—' : `${formatAmount(market.spreadActualBps, 2)} bps`} / {target}
        </dd>
        {market.spreadActualBps === null && <p className="mt-1 text-xs text-app-muted">Both working sides required</p>}
      </div>
      <div>
        <dt className="text-xs text-app-muted">Best Ask</dt>
        <dd className="mt-1 font-mono text-sm font-semibold tabular-nums text-app-text">
          {market.bestAsk === null ? '—' : formatPrice(market.bestAsk)}
        </dd>
      </div>
    </dl>
  )
}

function WorkingOrdersTable({ orders, pair }: { orders: WorkingOrder[]; pair: string | null }) {
  const assets = pairAssets(pair)
  const quantityUnit = assets?.base ?? '—'
  const valueUnit = assets?.quote ?? '—'

  return (
    <div className="overflow-x-auto rounded-card border border-app-border">
      <table className="w-full min-w-[760px] border-collapse text-left text-xs">
        <caption className="sr-only">Working orders for {pair ?? 'selected market'}</caption>
        <thead className="bg-app-surface-muted text-app-muted">
          <tr>
            <th scope="col" className="px-3 py-2.5 font-semibold">Side</th>
            <th scope="col" className="px-3 py-2.5 text-right font-semibold">Price ({valueUnit})</th>
            <th scope="col" className="px-3 py-2.5 text-right font-semibold">Remaining qty ({quantityUnit})</th>
            <th scope="col" className="px-3 py-2.5 text-right font-semibold">Remaining value ({valueUnit})</th>
            <th scope="col" className="px-3 py-2.5 font-semibold">Type</th>
            <th scope="col" className="px-3 py-2.5 font-semibold">Status</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-app-border">
          {orders.map((order, index) => (
            <tr key={`${order.side}-${order.price}-${index}`}>
              <th scope="row" className="whitespace-nowrap px-3 py-3 font-bold text-app-text">{order.side}</th>
              <td className="whitespace-nowrap px-3 py-3 text-right font-mono tabular-nums text-app-text">{formatPrice(order.price)}</td>
              <td className="whitespace-nowrap px-3 py-3 text-right font-mono tabular-nums text-app-text">{formatAssetAmount(order.remaining_quantity, quantityUnit)}</td>
              <td className="whitespace-nowrap px-3 py-3 text-right font-mono tabular-nums text-app-text">{formatAssetAmount(order.remaining_notional, valueUnit)}</td>
              <td className="whitespace-nowrap px-3 py-3 text-app-text">{order.order_type}</td>
              <td className="whitespace-nowrap px-3 py-3 text-app-text">{order.state === 'OPEN' ? 'Open' : 'Partially filled'}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

export function QuoteDetailsDialog({ open, onClose, market, orders, observedAt, onOpenOrders }: QuoteDetailsDialogProps) {
  const isObserved = orders !== null && observedAt !== null
  const titleDescription = market?.pair
    ? `${market.market === 'perpetual' ? 'Perpetual' : 'Spot'} ${market.pair}`
    : market ? (market.market === 'perpetual' ? 'Perpetual' : 'Spot') : 'Selected market'

  return (
    <Dialog
      open={open}
      onClose={onClose}
      placement="right"
      className="sm:max-w-6xl"
      title="Quote details"
      description={titleDescription}
    >
      {market && (
        <div className="space-y-5">
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-app-muted">
            <span>Working orders · Observed at {formatObservedAt(observedAt)}</span>
            <Badge tone={isObserved ? 'success' : 'warning'}>{isObserved ? 'Current snapshot' : 'Unverified'}</Badge>
          </div>

          {isObserved ? (
            <>
              <div className="grid gap-3 sm:grid-cols-2">
                <div className="rounded-card border border-app-border p-3">
                  <p className="text-xs font-semibold text-app-muted">BUY</p>
                  <p className="mt-1 font-mono text-sm font-bold tabular-nums text-app-text">{orders.filter((order) => order.side === 'BUY').length} working orders</p>
                </div>
                <div className="rounded-card border border-app-border p-3">
                  <p className="text-xs font-semibold text-app-muted">SELL</p>
                  <p className="mt-1 font-mono text-sm font-bold tabular-nums text-app-text">{orders.filter((order) => order.side === 'SELL').length} working orders</p>
                </div>
              </div>

              <QuoteSummary market={market} />

              <section aria-labelledby="quote-working-orders-title" className="space-y-3">
                <h3 id="quote-working-orders-title" className="text-base font-bold text-app-text">Working orders</h3>
                {orders.length > 0 ? (
                  <WorkingOrdersTable orders={orders} pair={market.pair} />
                ) : (
                  <p role="status" className="rounded-card border border-app-border p-4 text-sm text-app-muted">
                    No working orders in this snapshot.
                  </p>
                )}
              </section>

              {orders.length > 0 && orders.every((order) => order.side !== 'BUY') ? (
                <p className="text-sm text-app-muted">No working BUY orders in this snapshot.</p>
              ) : null}
            </>
          ) : (
            <div role="status" className="rounded-card border border-app-warning/40 bg-app-warning/5 p-4">
              <p className="text-sm font-semibold text-app-text">Current working orders could not be verified.</p>
              <p className="mt-1 text-xs text-app-muted">The latest snapshot is missing or its observation time is unavailable. No current order count is shown.</p>
            </div>
          )}

          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-app-border pt-3 text-xs text-app-muted">
            <span>Source: bot working-order snapshot</span>
            {onOpenOrders && (market.market === 'spot' || market.market === 'perpetual') && (
              <button
                type="button"
                onClick={() => {
                  onClose()
                  onOpenOrders(market.market as 'spot' | 'perpetual')
                }}
                className="inline-flex items-center gap-1 rounded font-semibold text-app-action hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
              >
                <span>Open in Orders &amp; fills</span>
                <ArrowUpRight size={13} aria-hidden="true" />
              </button>
            )}
          </div>
        </div>
      )}
    </Dialog>
  )
}
