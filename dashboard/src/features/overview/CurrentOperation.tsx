import type { ReactNode } from 'react'
import { Badge } from '../../shared/components/Badge'
import { Button } from '../../shared/components/Button'
import { Surface } from '../../shared/components/Surface'
import type { OverviewModel } from './model'
import type { MandateView } from './supplement'

const statusLabels: Record<MandateView['operationalStatus'], string> = {
  RUNNING: 'Running',
  STARTING: 'Starting',
  STOPPING: 'Stopping',
  STOPPED: 'Stopped',
  HALTED: 'Halted',
  STALE: 'Last observation is stale',
  UNKNOWN: 'State unverified',
}

export function CurrentOperation({ status, markets, observedAt, onQuoteDetails, guidance }: {
  status: MandateView['operationalStatus']
  markets: OverviewModel['markets']
  observedAt: string | null
  onQuoteDetails: (market: string) => void
  guidance?: ReactNode
}) {
  return (
    <Surface className="p-4 sm:p-5" role="region" aria-labelledby="current-operation-heading">
      <div className="flex flex-wrap items-center gap-3">
        <h2 id="current-operation-heading" className="text-base font-bold text-app-text">Current operation</h2>
        <Badge tone={status === 'RUNNING' ? 'success' : status === 'HALTED' ? 'danger' : 'neutral'}>
          {statusLabels[status]}
        </Badge>
      </div>
      {markets.length === 0 && <p className="mt-3 text-sm text-app-muted">No quote observation available.</p>}
      {markets.map((market) => {
        const fresh = market.observation === 'fresh'
        const hasCounts = fresh && market.sides.every((side) => side.orderCount !== null)
        const missingSides = hasCounts ? market.sides.filter((side) => side.orderCount === 0) : []
        const label = `${market.market === 'spot' ? 'Spot' : 'Perpetual'}${market.sample.pair ? ` ${market.sample.pair}` : ''}`
        return (
          <div key={market.market} className="mt-3 flex flex-wrap items-center gap-x-6 gap-y-3 border-t border-app-border pt-3">
            <div className="min-w-36">
              <h3 className="text-sm font-bold text-app-text">{label}</h3>
              {observedAt && <time dateTime={observedAt} className="text-xs text-app-muted">
                {fresh ? 'Observed at' : 'Last snapshot at'} {new Date(observedAt).toLocaleTimeString('en-GB')}
              </time>}
            </div>
            {market.sides.map((side) => (
              <div key={side.side} className="text-sm tabular-nums">
                <span className="mr-2 font-semibold uppercase text-app-text">{side.side}</span>
                <span className="text-app-muted">{fresh && side.orderCount !== null
                  ? `${side.orderCount} working ${side.orderCount === 1 ? 'order' : 'orders'}`
                  : 'Unverified'}</span>
              </div>
            ))}
            <Button variant="secondary" className="min-h-11 sm:ml-auto" onClick={() => onQuoteDetails(market.market)} aria-label={`View quote details for ${label}`}>
              View quote details
            </Button>
            {missingSides.length > 0 && (
              <ul className="w-full space-y-1 text-xs text-app-muted">
                {missingSides.map((side) => (
                  <li key={side.side}>
                    <span className="font-semibold uppercase text-app-text">{side.side}</span>
                    {' · '}{side.activity?.state === 'blocked' || side.activity?.state === 'pending'
                      ? side.activity.detail || 'No working orders observed.'
                      : 'No working orders observed.'}
                    {status === 'RUNNING' && !guidance && side.diagnosis?.next_action
                      ? ` ${side.diagnosis.next_action}` : ''}
                  </li>
                ))}
              </ul>
            )}
          </div>
        )
      })}
      {guidance}
    </Surface>
  )
}
