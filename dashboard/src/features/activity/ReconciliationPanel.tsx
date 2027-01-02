import { AlertTriangle, Loader2 } from 'lucide-react'
import type { components } from '../../core/api/schema'
import { Badge } from '../../shared/components/Badge'
import { Button } from '../../shared/components/Button'
import { CopyTextButton } from '../../shared/components/CopyTextButton'
import { GlossaryTooltip } from '../../shared/components/GlossaryTooltip'
import { Surface } from '../../shared/components/Surface'
import { humanizeReasonCode } from '../../shared/utils/glossary'
import { hasDifferences, isPreviousCheck } from '../../shared/utils/reconciliation'
import { buildIncidentBundle } from '../../shared/utils/incidentBundle'

type CheckReceipt = components['schemas']['ReconciliationReceiptOutput']
type CheckState = components['schemas']['ReconciliationReportOutput']['state']

export interface ReconciliationPanelProps {
  reconciliation?: components['schemas']['ReconciliationResponseOutput'] | null
  receipt?: CheckReceipt | null
  currentSessionId?: string | null
  canRequest?: boolean
  isChecking?: boolean
  isLoading?: boolean
  statusUnavailable?: boolean
  onRequestCheck?: () => void
  onViewSessionEvents?: () => void
}

const OVERDUE_MS = 24 * 60 * 60 * 1000

const states: Record<CheckState | 'loading' | 'read_error', {
  label: string
  tone: 'success' | 'danger' | 'warning' | 'neutral'
  description: string
}> = {
  matched: { label: 'Fully Matched', tone: 'success', description: 'Bot-owned orders and configured perpetual exposure matched within the inspected scope.' },
  mismatch: { label: 'Discrepancy Detected', tone: 'danger', description: 'Bot records differ from the exchange within the inspected scope.' },
  incomplete: { label: 'Incomplete', tone: 'warning', description: 'The check did not cover the full requested scope.' },
  unavailable: { label: 'Unavailable', tone: 'warning', description: 'The check could not establish a reconciliation result within the requested scope.' },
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
  currentSessionId,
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
  const shownCheck = receipt ?? reconciliation?.check
  const previous = state !== 'checking' && state !== 'loading' && state !== 'read_error' &&
    isPreviousCheck(shownCheck, currentSessionId)
  const current = states[state]
  const receiptFinishedAt = receipt?.report.finished_at
  const latestFinishedAt = latestReport?.finished_at
  const completedReport = latestFinishedAt && (!receiptFinishedAt || Date.parse(latestFinishedAt) > Date.parse(receiptFinishedAt))
    ? latestReport : receiptFinishedAt ? receipt?.report : null
  const previousCompleted = completedReport && isPreviousCheck(
    completedReport === latestReport ? reconciliation?.check : receipt, currentSessionId,
  )
  const markets = completedReport?.markets ?? []
  const completedMs = completedReport?.finished_at ? Date.parse(completedReport.finished_at) : NaN
  const isOverdue = !previousCompleted && Number.isFinite(completedMs) && Date.now() - completedMs >= OVERDUE_MS
  const allReasons = Array.from(new Set(markets.flatMap((m) => m.reasons ?? [])))
  const connectorUnavailable = state === 'unavailable' &&
    (report?.markets ?? []).some((market) => market.reasons.includes('authenticated_connector_unavailable'))
  const allDifferences = markets.flatMap((m) =>
    (m.differences ?? []).map((diff, idx) => ({ market: m.market, diff, key: `${m.market}-${idx}` })),
  )

  const getBundleText = () =>
    buildIncidentBundle({
      screenContext: 'Activity — Exchange Reconciliation',
      reconciliation: {
        state,
        finishedAt: completedReport?.finished_at ?? report?.finished_at ?? null,
        reasons: allReasons,
      },
      operatorNote:
        connectorUnavailable
          ? 'Please verify exchange connector availability for reconciliation.'
          : state === 'unavailable' || isOverdue
            ? 'Please review the stored reconciliation outcome and request a fresh check when available.'
          : undefined,
    })

  return (
    <div className="space-y-5">
      <Surface className="p-4 sm:p-6" role="region" aria-labelledby="current-check-heading">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="space-y-2">
            <div className="flex flex-wrap items-center gap-3">
              <h2 id="current-check-heading" className="text-lg font-bold text-app-text">{previous ? 'Previous session check' : 'Current check'}</h2>
              <Badge tone={previous ? (hasDifferences(report) ? 'danger' : 'neutral') : current.tone}>{current.label}</Badge>
              {isOverdue && <Badge tone="warning" size="sm">Overdue (&gt;24h)</Badge>}
            </div>
            <p className="max-w-2xl text-sm text-app-muted">{current.description}</p>
            {previous && shownCheck && <p className="text-xs text-app-muted">Requested <CheckTime timestamp={shownCheck.created_at} /></p>}
            {(state === 'matched' || state === 'mismatch' || state === 'incomplete' || state === 'unavailable') && report?.finished_at && (
              <p className="text-xs text-app-muted">Completed <CheckTime timestamp={report.finished_at} /></p>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {onViewSessionEvents && <Button variant="ghost" onClick={onViewSessionEvents}>View session events</Button>}
            <CopyTextButton getText={getBundleText} size="md" />
            {onRequestCheck && (
              <Button variant="secondary" onClick={onRequestCheck} disabled={isChecking || !canRequest}>
                {isChecking && <Loader2 size={14} className="motion-safe:animate-spin" aria-hidden="true" />}
                {isChecking ? 'Reconciling…' : 'Request Reconciliation'}
              </Button>
            )}
          </div>
        </div>

        {(isOverdue || (!previous && state === 'unavailable')) && (
          <div
            role="status"
            className="mt-4 flex items-start gap-2.5 rounded-button border border-app-warning/40 bg-app-warning/10 px-3 py-2.5 text-xs text-app-text"
          >
            <AlertTriangle size={14} className="mt-0.5 shrink-0 text-app-warning" aria-hidden="true" />
            <div className="space-y-1">
              <p className="font-semibold">
                {connectorUnavailable
                  ? 'Connector unavailable when this check ran'
                  : isOverdue ? 'Latest completed check is over 24 hours old' : 'Reconciliation result unavailable'}
              </p>
              <p className="text-app-muted">
                {connectorUnavailable
                  ? 'Connection status may have changed since this check. '
                  : 'The stored outcome describes the time the check ran. '}
                Select <strong>Request Reconciliation</strong> to inspect the exchange again.
              </p>
            </div>
          </div>
        )}

        <p className="mt-4 border-t border-app-border pt-3 text-xs text-app-muted">
          Safe read-only check: compares bot-owned orders and configured perpetual exposure with exchange records. It does not place, cancel, or modify orders or positions.
        </p>
      </Surface>

      <Surface className="p-4 sm:p-6" role="region" aria-labelledby="completed-check-heading">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <h2 id="completed-check-heading" className="text-lg font-bold text-app-text">Latest completed check{previousCompleted && ' · Previous session'}</h2>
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
                        <th scope="row" className="p-3 font-semibold text-app-text">
                          {market.market === 'spot' ? 'Spot' : 'Perpetual'}
                        </th>
                        <td className="p-3"><Badge tone={states[market.state].tone}>{states[market.state].label}</Badge></td>
                        <td className="p-3 text-right tabular-nums">{market.orders_checked}</td>
                        <td className="p-3 text-right tabular-nums">{market.fills_checked}</td>
                        <td className="p-3 text-right tabular-nums">{market.positions_checked}</td>
                        <td className="p-3 text-app-muted">
                          {market.reasons.length > 0 ? (
                            <div className="space-y-1">
                              {market.reasons.map((code) => {
                                const info = humanizeReasonCode(code)
                                return (
                                  <div key={code} className="space-y-0.5">
                                    <span className="inline-flex items-center gap-1 font-medium text-app-text">
                                      {info.label}
                                      {code === 'authenticated_connector_unavailable' && (
                                        <GlossaryTooltip term="authenticated_connector_unavailable" iconSize={12} />
                                      )}
                                    </span>
                                    <span className="block font-mono text-[10px] text-app-muted">{code}</span>
                                  </div>
                                )
                              })}
                            </div>
                          ) : '—'}
                          {(market.local_observed_at || market.exchange_observed_at) && (
                            <span className="mt-1 block font-mono text-[10px] text-app-muted">
                              {market.exchange_observed_at
                                ? `Venue: ${new Date(market.exchange_observed_at).toLocaleString()}`
                                : market.local_observed_at
                                  ? `Local: ${new Date(market.local_observed_at).toLocaleString()}`
                                  : null}
                            </span>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            {allDifferences.length > 0 && (
              <div className="mt-4 space-y-2">
                <h3 className="text-xs font-bold uppercase tracking-wider text-app-danger">
                  Reported differences ({allDifferences.length})
                </h3>
                <div className="overflow-x-auto rounded-card border border-app-danger/35">
                  <table className="w-full min-w-[540px] text-left text-xs">
                    <thead className="bg-app-danger/10 text-app-danger">
                      <tr>
                        <th scope="col" className="p-2.5">Market</th>
                        <th scope="col" className="p-2.5">Kind</th>
                        <th scope="col" className="p-2.5">Pair / Side</th>
                        <th scope="col" className="p-2.5">Local</th>
                        <th scope="col" className="p-2.5">Exchange</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-app-border">
                      {allDifferences.map(({ key, market, diff }) => (
                        <tr key={key}>
                          <td className="p-2.5 font-semibold capitalize text-app-text">{market}</td>
                          <td className="p-2.5 font-mono text-app-text">{diff.kind}</td>
                          <td className="p-2.5 font-mono text-app-muted">
                            {[diff.pair, diff.side].filter(Boolean).join(' ') || '—'}
                          </td>
                          <td className="p-2.5 font-mono text-app-muted">{diff.local ?? '—'}</td>
                          <td className="p-2.5 font-mono text-app-muted">{diff.exchange ?? '—'}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
          </>
        ) : <p className="mt-2 text-sm text-app-muted">No completed check is available.</p>}
      </Surface>
    </div>
  )
}
