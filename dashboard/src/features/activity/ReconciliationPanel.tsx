import { Loader2 } from 'lucide-react'
import type { components } from '../../core/api/schema'
import { Badge } from '../../shared/components/Badge'
import { Button } from '../../shared/components/Button'
import { Surface } from '../../shared/components/Surface'

type CheckReceipt = components['schemas']['ReconciliationReceiptOutput']
type CheckState = components['schemas']['ReconciliationReportOutput']['state']

export interface ReconciliationPanelProps {
  reconciliation?: components['schemas']['ReconciliationResponseOutput'] | null
  receipt?: CheckReceipt | null
  canRequest?: boolean
  isChecking?: boolean
  isLoading?: boolean
  statusUnavailable?: boolean
  onRequestCheck?: () => void
  onViewSessionEvents?: () => void
}

const states: Record<CheckState | 'loading' | 'read_error', {
  label: string
  tone: 'success' | 'danger' | 'warning' | 'neutral'
  description: string
}> = {
  matched: { label: 'Fully Matched', tone: 'success', description: 'Bot-owned orders and configured perpetual exposure matched within the inspected scope.' },
  mismatch: { label: 'Discrepancy Detected', tone: 'danger', description: 'Bot records differ from the exchange within the inspected scope.' },
  incomplete: { label: 'Incomplete', tone: 'warning', description: 'The check did not cover the full requested scope.' },
  unavailable: { label: 'Unavailable', tone: 'warning', description: 'The exchange could not be reached for this check.' },
  not_checked: { label: 'Not Checked', tone: 'neutral', description: 'No reconciliation result is available yet.' },
  checking: { label: 'Reconciling', tone: 'warning', description: 'The check is comparing bot records with exchange data.' },
  loading: { label: 'Loading', tone: 'neutral', description: 'Reading the latest reconciliation status.' },
  read_error: { label: 'Status unavailable', tone: 'warning', description: 'The latest reconciliation status could not be loaded.' },
}

function CheckTime({ timestamp }: { timestamp: string }) {
  return <time dateTime={timestamp}>{new Date(timestamp).toLocaleString()}</time>
}

export function ReconciliationPanel({
  reconciliation,
  receipt,
  isChecking = false,
  isLoading = false,
  statusUnavailable = false,
  canRequest = false,
  onRequestCheck,
  onViewSessionEvents,
}: ReconciliationPanelProps) {
  const latestReport = reconciliation?.check?.report ?? reconciliation?.report
  const report = receipt?.report ?? latestReport
  const state = isChecking ? 'checking' : receipt ? receipt.report.state
    : statusUnavailable ? 'read_error' : isLoading ? 'loading' : report?.state ?? 'not_checked'
  const current = states[state]
  const receiptFinishedAt = receipt?.report.finished_at
  const latestFinishedAt = latestReport?.finished_at
  const completedReport = latestFinishedAt && (!receiptFinishedAt || Date.parse(latestFinishedAt) > Date.parse(receiptFinishedAt))
    ? latestReport : receiptFinishedAt ? receipt?.report : null
  const markets = completedReport?.markets ?? []

  return (
    <div className="space-y-5">
      <Surface className="p-4 sm:p-6" role="region" aria-labelledby="current-check-heading">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="space-y-2">
            <div className="flex flex-wrap items-center gap-3">
              <h2 id="current-check-heading" className="text-lg font-bold text-app-text">Current check</h2>
              <Badge tone={current.tone}>{current.label}</Badge>
            </div>
            <p className="text-sm text-app-muted">{current.description}</p>
            {(state === 'matched' || state === 'mismatch' || state === 'incomplete' || state === 'unavailable') && report?.finished_at && (
              <p className="text-xs text-app-muted">Completed <CheckTime timestamp={report.finished_at} /></p>
            )}
          </div>
          <div className="flex flex-wrap gap-2">
            {onViewSessionEvents && <Button variant="ghost" onClick={onViewSessionEvents}>View session events</Button>}
            {onRequestCheck && (
              <Button variant="secondary" onClick={onRequestCheck} disabled={isChecking || !canRequest}>
                {isChecking && <Loader2 size={14} className="motion-safe:animate-spin" aria-hidden="true" />}
                {isChecking ? 'Reconciling…' : 'Request Reconciliation'}
              </Button>
            )}
          </div>
        </div>
        <p className="mt-4 border-t border-app-border pt-3 text-xs text-app-muted">
          Checks compare bot-owned orders and configured perpetual exposure with exchange records. They do not modify exchange orders or positions.
        </p>
      </Surface>

      <Surface className="p-4 sm:p-6" role="region" aria-labelledby="completed-check-heading">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <h2 id="completed-check-heading" className="text-lg font-bold text-app-text">Latest completed check</h2>
          {completedReport?.finished_at && <p className="text-xs text-app-muted"><CheckTime timestamp={completedReport.finished_at} /></p>}
        </div>
        {completedReport ? (
          <>
            <p className="mt-2 text-sm text-app-muted">Outcome: {states[completedReport.state].label}</p>
            {markets.length > 0 && (
              <div className="mt-4 overflow-x-auto rounded-card border border-app-border">
                <table className="w-full min-w-[620px] text-left text-xs">
                  <caption className="sr-only">Markets inspected in the latest completed check</caption>
                  <thead className="bg-app-surface-muted text-app-muted">
                    <tr>
                      <th scope="col" className="p-3">Market</th>
                      <th scope="col" className="p-3">Outcome</th>
                      <th scope="col" className="p-3 text-right">Orders</th>
                      <th scope="col" className="p-3 text-right">Fills</th>
                      <th scope="col" className="p-3 text-right">Positions</th>
                      <th scope="col" className="p-3">Details</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-app-border">
                    {markets.map((market) => (
                      <tr key={market.market}>
                        <th scope="row" className="p-3 font-semibold text-app-text">{market.market === 'spot' ? 'Spot' : 'Perpetual'}</th>
                        <td className="p-3"><Badge tone={states[market.state].tone}>{states[market.state].label}</Badge></td>
                        <td className="p-3 text-right tabular-nums">{market.orders_checked}</td>
                        <td className="p-3 text-right tabular-nums">{market.fills_checked}</td>
                        <td className="p-3 text-right tabular-nums">{market.positions_checked}</td>
                        <td className="p-3 text-app-muted">{market.reasons.length > 0 ? market.reasons.join(', ') : '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </>
        ) : <p className="mt-2 text-sm text-app-muted">No completed check is available.</p>}
      </Surface>
    </div>
  )
}
