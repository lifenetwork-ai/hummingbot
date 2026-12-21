import { Activity, ChevronRight, Clock, Eye, EyeOff } from 'lucide-react'
import type { components } from '../../core/api/schema'
import type { EventFilters } from '../history/filters'
import { Badge } from '../../shared/components/Badge'
import { Button } from '../../shared/components/Button'
import { CursorPagination } from '../../shared/components/CursorPagination'
import { Surface } from '../../shared/components/Surface'
import { humanizeReasonCode } from '../../shared/utils/glossary'
import { HistoryFiltersBar } from './HistoryFiltersBar'

type SessionEvent = components['schemas']['MMEventViewOutput']

export interface SessionEventsTimelineProps {
  events?: SessionEvent[]
  isLoading?: boolean
  filters?: EventFilters
  validationErrors?: Record<string, string>
  onFilterChange?: (filters: EventFilters) => void
  showTechnicalLogs?: boolean
  onToggleTechnicalLogs?: () => void
  hasMore?: boolean
  onLoadMore?: () => void
}

function summarizeGuardSide(value: unknown): string | null {
  if (value === null || value === undefined) return null
  if (typeof value === 'string') return humanizeReasonCode(value).label
  if (typeof value === 'object') {
    const rec = value as Record<string, unknown>
    const reason = typeof rec.reason_code === 'string' ? rec.reason_code : null
    const ready = typeof rec.ready === 'boolean' ? rec.ready : null
    const state = typeof rec.state === 'string' ? rec.state : null
    if (reason) return humanizeReasonCode(reason).label
    if (state) return state
    if (ready !== null) return ready ? 'Ready' : 'Unverified'
  }
  return null
}

function renderEventSummary(ev: SessionEvent) {
  const payload = ev.payload && typeof ev.payload === 'object' ? (ev.payload as Record<string, unknown>) : null

  if (ev.event_type === 'guard_changed') {
    const market = typeof payload?.market === 'string' ? payload.market.toUpperCase() : null
    const prev = summarizeGuardSide(payload?.previous)
    const curr = summarizeGuardSide(payload?.current)
    return (
      <p className="mt-1 leading-relaxed text-app-text">
        Guard state updated{market ? ` (${market})` : ''}:{' '}
        <strong className="font-semibold">
          {prev && curr ? `${prev} → ${curr}` : curr ?? prev ?? 'Diagnostic update recorded'}
        </strong>
        {ev.new_profile && (
          <span className="ml-2 text-2xs text-app-muted">
            (active profile: <span className="font-mono">{ev.new_profile}</span>)
          </span>
        )}
      </p>
    )
  }

  if (ev.event_type === 'session_created' && ev.new_profile) {
    return (
      <p className="mt-1 leading-relaxed text-app-text">
        Session started with profile: <strong className="font-mono">{ev.new_profile}</strong>
      </p>
    )
  }

  if (
    (ev.event_type === 'session_switched' || ev.event_type === 'session_replaced') &&
    ev.new_profile
  ) {
    return (
      <p className="mt-1 leading-relaxed text-app-text">
        {ev.old_profile && ev.old_profile !== ev.new_profile ? (
          <>
            Switched profile: <strong className="font-mono">{ev.old_profile}</strong> →{' '}
            <strong className="font-mono">{ev.new_profile}</strong>
          </>
        ) : (
          <>
            Switched to Profile: <strong className="font-mono">{ev.new_profile}</strong>
          </>
        )}
      </p>
    )
  }

  if ((ev.event_type === 'step_started' || ev.event_type === 'step_changed') && ev.new_profile) {
    return (
      <p className="mt-1 leading-relaxed text-app-text">
        {ev.old_profile && ev.old_profile !== ev.new_profile ? (
          <>
            Random step changed profile: <strong className="font-mono">{ev.old_profile}</strong> →{' '}
            <strong className="font-mono">{ev.new_profile}</strong>
          </>
        ) : (
          <>
            Step active with profile: <strong className="font-mono">{ev.new_profile}</strong>
          </>
        )}
      </p>
    )
  }

  if (ev.event_type === 'stop_requested') {
    return <p className="mt-1 leading-relaxed text-app-text">Stop requested for active session.</p>
  }
  if (ev.event_type === 'session_stopped') {
    return <p className="mt-1 leading-relaxed text-app-text">Session stopped cleanly.</p>
  }
  if (ev.event_type === 'session_expired') {
    return <p className="mt-1 leading-relaxed text-app-text">Timed session duration expired.</p>
  }
  if (ev.event_type === 'recovery_session_linked') {
    return <p className="mt-1 leading-relaxed text-app-text">Recovery state linked to session.</p>
  }

  return ev.new_profile ? (
    <p className="mt-1 leading-relaxed text-app-muted">
      Active profile during event: <strong className="font-mono text-app-text">{ev.new_profile}</strong>
    </p>
  ) : null
}

export function SessionEventsTimeline({
  events = [],
  isLoading,
  filters,
  onFilterChange,
  validationErrors,
  showTechnicalLogs = false,
  onToggleTechnicalLogs,
  hasMore,
  onLoadMore,
}: SessionEventsTimelineProps) {
  const explicitlyRequestingObserver =
    filters?.event_type === 'guard_changed' || filters?.source === 'observer'
  const effectiveShowTechnical = showTechnicalLogs || explicitlyRequestingObserver

  return (
    <Surface className="space-y-4 p-5 md:p-6">
      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-app-border/80 pb-3">
        <div>
          <div className="flex items-center gap-2">
            <Activity size={18} className="text-app-action" />
            <h3 className="font-heavy text-lg font-bold text-app-text">
              Session Events Timeline
            </h3>
          </div>
          <p className="mt-1 text-xs text-app-muted">
            Key session lifecycle changes (starts, switches, stops, steps). Guard state changes are excluded by default.
          </p>
        </div>

        {!explicitlyRequestingObserver && onToggleTechnicalLogs && (
          <Button
            size="sm"
            variant="secondary"
            onClick={onToggleTechnicalLogs}
            className="gap-1.5"
          >
            {effectiveShowTechnical ? (
              <>
                <EyeOff size={13} aria-hidden="true" />
                <span>Hide guard changes</span>
              </>
            ) : (
              <>
                <Eye size={13} aria-hidden="true" />
                <span>
                  Show all technical logs
                </span>
              </>
            )}
          </Button>
        )}
      </div>

      {/* Filter Bar */}
      {filters && onFilterChange && (
        <HistoryFiltersBar
          mode="events"
          filters={filters}
          onChange={onFilterChange} validationErrors={validationErrors}
        />
      )}

      <div className="mt-2">
        {isLoading ? (
          <div className="p-8 text-center text-xs text-app-muted">
            Loading session events…
          </div>
        ) : events.length === 0 ? (
          <div className="p-8 text-center text-xs text-app-muted">
            {effectiveShowTechnical && !filters?.event_type && !filters?.source
              ? 'No session events recorded yet.'
              : 'No session events match the current filters.'}
          </div>
        ) : (
          <ol className="relative ml-3 space-y-4 border-l border-app-border/80 text-xs">
            {events.map((ev, idx) => (
              <li key={ev.id || idx} className="ml-4">
                <div className="absolute -left-1.5 mt-1.5 h-3 w-3 rounded-full border border-app-surface bg-app-action" />
                <div className="flex flex-wrap items-center gap-2">
                  <Badge size="sm" tone={ev.event_type === 'guard_changed' ? 'warning' : 'brand'} className="font-mono">
                    {ev.event_type}
                  </Badge>
                  <span className="flex items-center gap-1 font-mono text-2xs text-app-muted">
                    <Clock size={11} />
                    <span>{ev.created_at ? new Date(ev.created_at).toLocaleString() : '—'}</span>
                  </span>
                  {ev.source && (
                    <span className="text-2xs text-app-muted">
                      source: {ev.source}
                    </span>
                  )}
                </div>
                {renderEventSummary(ev)}
                {ev.payload && typeof ev.payload === 'object' && Object.keys(ev.payload).length > 0 && (
                  <details className="group mt-1">
                    <summary className="inline-flex cursor-pointer select-none list-none items-center gap-1 font-mono text-2xs text-app-muted transition-colors hover:text-app-text [&::-webkit-details-marker]:hidden">
                      <ChevronRight size={11} className="transition-transform group-open:rotate-90" />
                      <span>Technical payload ({Object.keys(ev.payload).length} keys)</span>
                    </summary>
                    <pre className="mt-1 max-h-64 max-w-full overflow-auto whitespace-pre-wrap break-all rounded-card border border-app-border/60 bg-app-surface px-3 py-2 font-mono text-2xs leading-relaxed text-app-muted">
                      {JSON.stringify(ev.payload, null, 2)}
                    </pre>
                  </details>
                )}
              </li>
            ))}
          </ol>
        )}
      </div>

      {/* Pagination */}
      <CursorPagination
        itemLabel="event"
        hasMore={hasMore}
        isLoading={isLoading}
        onLoadMore={onLoadMore}
      />
    </Surface>
  )
}
