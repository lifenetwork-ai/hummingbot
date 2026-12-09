import { ArrowDownRight, ArrowUpRight, Eye } from 'lucide-react'
import type { components } from '../../core/api/schema'
import { Badge } from '../../shared/components/Badge'
import { Button } from '../../shared/components/Button'
import { CopyableId } from '../../shared/components/CopyableId'
import { formatPairAmount, formatPrice } from '../../shared/utils/formatters'

export interface WorkingOrdersTableProps {
  orders: components['schemas']['OrderViewOutput'][]
  isLoading?: boolean
  nextCursor?: boolean
  isFetchingNextPage?: boolean
  error?: Error | null
  onNextPage?: () => void
  onSelectOrder: (order: components['schemas']['OrderViewOutput']) => void
}

export function WorkingOrdersTable({ orders, isLoading, nextCursor, isFetchingNextPage, error, onNextPage, onSelectOrder }: WorkingOrdersTableProps) {
  return (
    <div className="overflow-x-auto rounded-card border border-app-border bg-app-surface">
      <table className="w-full min-w-[780px] text-left text-xs">
        <thead>
          <tr className="border-b border-app-border bg-app-surface-muted/60 text-app-muted font-semibold">
            <th scope="col" className="p-3">Side</th>
            <th scope="col" className="p-3">Market / pair</th>
            <th scope="col" className="p-3">Recorded status</th>
            <th scope="col" className="p-3 text-right">Price</th>
            <th scope="col" className="p-3 text-right">Recorded remaining quantity</th>
            <th scope="col" className="p-3">Last record update</th>
            <th scope="col" className="p-3 text-right">Details</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-app-border/60">
          {isLoading ? (
            <tr>
              <td colSpan={7} className="p-8 text-center text-app-muted">
                Loading open orders in bot data...
              </td>
            </tr>
          ) : error ? (
            <tr><td colSpan={7} className="p-8 text-center text-app-danger"><span role="alert">Failed to load open orders in bot data. Try reloading or check permissions.</span></td></tr>
          ) : orders.length === 0 ? (
            <tr>
              <td colSpan={7} className="p-8 text-center text-app-muted">
                No open orders found on this results page.
              </td>
            </tr>
          ) : (
            orders.map((o) => {
              return (
                <tr key={o.id} className="transition-colors hover:bg-app-surface-muted/30">
                  <td className="p-3">
                    {o.side ? (
                      <Badge tone={o.side === 'BUY' ? 'success' : 'danger'} className="gap-0.5 text-[10px] font-bold">
                        {o.side === 'BUY' ? <ArrowUpRight size={11} aria-hidden="true" /> : <ArrowDownRight size={11} aria-hidden="true" />}
                        {o.side}
                      </Badge>
                    ) : '—'}
                  </td>
                  <td className="p-3">
                    <div className="whitespace-nowrap font-semibold text-app-text">{o.pair} <span className="font-normal text-app-muted">· {o.market === 'spot' ? 'Spot' : 'Perpetual'}</span></div>
                    <CopyableId id={o.id} truncateLength={8} copyLabel="Copy order ID" codeClassName="text-[11px] text-app-muted" />
                  </td>
                  <td className="p-3">
                    <Badge tone="neutral" className="whitespace-nowrap text-[10px]">Open in bot data</Badge>
                    <div className="mt-1 text-app-muted">{o.status}</div>
                  </td>
                  <td className="p-3 text-right font-mono font-bold tabular-nums text-app-text" title={o.price}>{formatPrice(o.price)}</td>
                  <td className="p-3 text-right font-mono tabular-nums text-app-text" title={o.recorded_remaining_amount ?? undefined}>
                    {formatPairAmount(o.recorded_remaining_amount, o.pair)}
                  </td>
                  <td className="p-3 font-mono tabular-nums text-app-muted">
                    <time dateTime={o.updated_at}>{new Date(o.updated_at).toLocaleString()}</time>
                  </td>
                  <td className="p-3 text-right">
                    <button
                      type="button"
                      onClick={() => onSelectOrder(o)}
                      className="inline-flex items-center gap-1 rounded-button bg-app-surface-muted px-2 py-1 text-[11px] font-semibold text-app-action hover:bg-app-accent/10 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-app-action"
                    >
                      <Eye size={12} aria-hidden="true" />
                      <span>View</span>
                    </button>
                  </td>
                </tr>
              )
            })
          )}
        </tbody>
      </table>
      {nextCursor && onNextPage && (
        <div className="flex justify-center border-t border-app-border p-3">
          <Button variant="secondary" onClick={onNextPage} disabled={isFetchingNextPage} className="h-8 px-3 text-xs gap-1">
            <span>{isFetchingNextPage ? 'Loading...' : 'Load more recorded orders'}</span>
          </Button>
        </div>
      )}
    </div>
  )
}
