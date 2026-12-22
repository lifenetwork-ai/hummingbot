import type { ReadInput } from '../../core/api/admin'
/** Default page size for cursor-paginated history lists; small pages keep the first paint cheap. */
export const DEFAULT_HISTORY_PAGE_SIZE = 10
/** Event types recorded by the bot (see backend `mm_event.py`); bounded, so they can be a select. */
export const EVENT_TYPES = ['session_created', 'session_switched', 'session_replaced', 'recovery_session_linked', 'stop_requested', 'session_stopped', 'session_expired', 'step_started', 'step_changed', 'guard_changed'] as const
export type CommandFilters = Omit<NonNullable<ReadInput<'listCommands'>['query']>, 'cursor'>
export type EventFilters = Omit<NonNullable<ReadInput<'getSessionEvents'>['query']>, 'cursor'>
export type AuditFilters = Omit<NonNullable<ReadInput<'getAdminAudit'>['query']>, 'cursor'>
export function sessionEventQuery(filters: EventFilters, showTechnicalLogs: boolean): EventFilters {
  return showTechnicalLogs || filters.event_type === 'guard_changed' || filters.source === 'observer'
    ? filters
    : { ...filters, exclude_event_type: 'guard_changed' }
}

export type HistoryFilters = { commands: CommandFilters; events: EventFilters; audit: AuditFilters }

/** API time filters are UTC instants, not date-only values with an assumed browser timezone. */
export function validateHistoryFilters(input: CommandFilters | EventFilters | AuditFilters) {
  const errors: Record<string, string> = {}
  if (input.limit !== undefined && (!Number.isSafeInteger(input.limit) || input.limit < 1 || input.limit > 500)) errors.limit = 'limit_out_of_range'
  if ('from_time' in input || 'to_time' in input) {
    const from = 'from_time' in input ? input.from_time : null
    const to = 'to_time' in input ? input.to_time : null
    const valid = (value: unknown) => value === null || value === undefined || typeof value === 'string' && /T.*(?:Z|[+-]\d{2}:\d{2})$/.test(value) && Number.isFinite(Date.parse(value))
    if (!valid(from)) errors.from_time = 'utc_instant_required'
    if (!valid(to)) errors.to_time = 'utc_instant_required'
    if (typeof from === 'string' && typeof to === 'string' && valid(from) && valid(to) && Date.parse(from) >= Date.parse(to)) errors.to_time = 'range_must_be_half_open'
  }
  return { valid: Object.keys(errors).length === 0, errors }
}
