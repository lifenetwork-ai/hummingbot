import { FileSearch, FileText } from 'lucide-react'
import type { components } from '../../core/api/schema'
import type { AuditFilters } from '../history/filters'
import { Badge } from '../../shared/components/Badge'
import { CopyableId } from '../../shared/components/CopyableId'
import { CursorPagination } from '../../shared/components/CursorPagination'
import { Surface } from '../../shared/components/Surface'
import { HistoryFiltersBar } from '../activity/HistoryFiltersBar'

function RecoveryDetails({ entry }: { entry: components['schemas']['AuditEventResponseOutput'] }) {
  if (!entry.action.startsWith('automatic_recovery_') && !entry.action.startsWith('recovery_')) return null
  const orderId = typeof entry.details?.order_id === 'string' ? entry.details.order_id : null
  if (!orderId && !entry.reason_code) return null
  return (
    <div className="mt-1 space-y-1 text-xs text-app-muted">
      {entry.reason_code && <div className="break-words">Reason: <code>{entry.reason_code}</code></div>}
      {orderId && (
        <div className="flex items-center gap-1">
          Order <CopyableId id={orderId} truncateLength={12} copyLabel="Copy order ID" />
        </div>
      )}
    </div>
  )
}

export interface SecurityAuditViewProps {
  entries?: components['schemas']['AuditEventResponseOutput'][]
  auditData?: components['schemas']['AuditPageOutput'] | null
  isLoading?: boolean
  error?: string
  hasMore?: boolean
  onLoadMore?: () => void
  filters?: AuditFilters
  onFilterChange?: (filters: AuditFilters) => void
  validationErrors?: Record<string, string>
  onInspectOperation?: (operationId: string) => void
  accounts?: Pick<components['schemas']['AccountResponseOutput'], 'id' | 'email' | 'role'>[]
  exchanges?: string[]
  connectors?: string[]
}

export function SecurityAuditView({
  entries,
  auditData,
  isLoading,
  error,
  hasMore,
  onLoadMore,
  filters,
  onFilterChange,
  validationErrors,
  onInspectOperation,
  accounts,
  exchanges,
  connectors,
}: SecurityAuditViewProps) {
  const items = entries ?? auditData?.items ?? []

  return (
    <Surface className="p-5 md:p-6 space-y-4">
      <div className="border-b border-app-border/80 pb-4">
        <div className="flex items-center gap-2">
          <FileText size={20} className="text-app-action" />
          <h3 className="font-heavy text-lg font-bold text-app-text">
            Security & Audit Log
          </h3>
        </div>
        <p className="mt-1 text-xs text-app-muted">
          System intervention history: Track access permission changes, credential updates, and session interventions.
        </p>
      </div>

      {/* Filter Bar if filters & onFilterChange are supplied */}
      {filters && onFilterChange && (
        <HistoryFiltersBar
          mode="audit"
          filters={filters}
          onChange={onFilterChange}
          validationErrors={validationErrors}
          accounts={accounts}
          exchanges={exchanges}
          connectors={connectors}
        />
      )}

      <div className="overflow-x-auto rounded-card border border-app-border">
        <table className="w-full min-w-[780px] text-left text-xs">
          <thead>
            <tr className="border-b border-app-border bg-app-surface-muted/60 text-app-muted font-semibold">
              <th className="p-3">Timestamp</th>
              <th className="p-3">Actor</th>
              <th className="p-3">Action</th>
              <th className="p-3">Outcome</th>
              <th className="p-3">Exchange / Connector</th>
              <th className="p-3">Operation ID</th>
              <th className="p-3">Role</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-app-border/60">
            {isLoading ? (
              <tr>
                <td colSpan={7} className="p-6 text-center text-app-muted">
                  Loading security audit log...
                </td>
              </tr>
            ) : items.length === 0 ? (
              <tr>
                <td colSpan={7} className="p-6 text-center text-app-muted">
                  No audit events recorded.
                </td>
              </tr>
            ) : (
              items.map((entry, idx) => (
                <tr key={idx} className="hover:bg-app-surface-muted/30">
                  <td className="p-3 font-mono text-app-muted whitespace-nowrap">
                    {entry.created_at ? new Date(entry.created_at).toLocaleString('en-US') : '—'}
                  </td>
                  <td className="p-3 font-mono font-semibold text-app-text">
                    {entry.actor_email ? (
                      entry.actor_email
                    ) : entry.actor_id ? (
                      <CopyableId id={entry.actor_id} truncateLength={10} copyLabel="Copy actor ID" />
                    ) : (
                      <span className="text-app-muted italic">Unknown</span>
                    )}
                  </td>
                  <td className="p-3">
                    <Badge size="sm" tone="neutral" className="font-mono">
                      {entry.action}
                    </Badge>
                    <RecoveryDetails entry={entry} />
                  </td>
                  <td className="p-3">
                    <Badge size="sm"
                      tone={
                        ['success', 'succeeded'].includes(entry.outcome)
                          ? 'success'
                          : ['denied', 'failure', 'failed'].includes(entry.outcome)
                            ? 'danger'
                            : entry.outcome === 'blocked'
                              ? 'warning'
                              : 'neutral'
                      }
                      className="font-mono capitalize"
                    >
                      {entry.outcome ?? '—'}
                    </Badge>
                  </td>
                  <td className="p-3 font-mono text-app-text">
                    {entry.exchange ? `${entry.exchange} (${entry.connector || '—'})` : '—'}
                  </td>
                  <td className="p-3 font-mono text-app-text">
                    {entry.operation_id ? (
                      <div className="flex items-center gap-1">
                        <CopyableId id={entry.operation_id} truncateLength={10} copyLabel="Copy operation ID" />
                        {onInspectOperation && (
                          <button
                            type="button"
                            onClick={() => onInspectOperation(entry.operation_id!)}
                            className="p-1 text-app-muted hover:text-app-action"
                            title="Inspect this operation"
                          >
                            <FileSearch size={12} />
                          </button>
                        )}
                      </div>
                    ) : (
                      <span className="text-app-muted">—</span>
                    )}
                  </td>
                  <td className="p-3 font-mono text-app-muted capitalize">
                    {entry.actor_role || entry.actor_kind || '—'}
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>

      {error && (
        <p role="alert" className="mt-3 text-xs text-app-danger">
          {error}
        </p>
      )}

      <div className="mt-4">
        <CursorPagination
          itemLabel="log"
          pluralLabel="logs"
          hasMore={hasMore}
          isLoading={isLoading}
          onLoadMore={onLoadMore}
        />
      </div>
    </Surface>
  )
}
