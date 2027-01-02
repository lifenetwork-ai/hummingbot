import type { components } from '../../core/api/schema'

type Receipt = components['schemas']['ReconciliationReceiptOutput']
type Result = components['schemas']['ReconciliationResponseOutput']

const OVERDUE_THRESHOLD_MS = 24 * 60 * 60 * 1000

export interface ReconciliationSummaryData {
  state: string | null
  previousState?: string
  finishedAt: string | null
  isOverdue: boolean
  overdueLabel: string | null
  reasons: string[]
  needsAttention: boolean
}

function computeOverdue(finishedAt: string | null | undefined): { isOverdue: boolean; overdueLabel: string | null } {
  if (!finishedAt) return { isOverdue: false, overdueLabel: null }
  const parsed = Date.parse(finishedAt)
  if (!Number.isFinite(parsed)) return { isOverdue: false, overdueLabel: null }
  const ageMs = Date.now() - parsed
  if (ageMs < OVERDUE_THRESHOLD_MS) return { isOverdue: false, overdueLabel: null }
  const days = Math.floor(ageMs / OVERDUE_THRESHOLD_MS)
  const hours = Math.floor((ageMs % OVERDUE_THRESHOLD_MS) / (60 * 60 * 1000))
  return {
    isOverdue: true,
    overdueLabel: days >= 1 ? `${days}d ${hours}h ago` : `${hours}h ago`,
  }
}

export function isPreviousCheck(check?: Receipt | null, currentSessionId?: string | null) {
  return Boolean(currentSessionId && check?.session_id && check.session_id !== currentSessionId &&
    (check.status === 'succeeded' || check.status === 'failed') && check.report.state !== 'checking')
}

export function hasDifferences(report?: Receipt['report']) {
  return report?.state === 'mismatch' || Boolean(report?.markets?.some(m => m.state === 'mismatch' || m.differences?.length))
}

export function summarizeReconciliation(result?: Result, currentSessionId?: string | null): ReconciliationSummaryData {
  const report = result?.check?.report ?? result?.report
  const previousState = isPreviousCheck(result?.check, currentSessionId) ? report?.state : undefined
  // A new session does not resolve a discrepancy on the shared account.
  if (previousState && !hasDifferences(report)) {
    return { state: 'not_checked', previousState, finishedAt: null, reasons: [], isOverdue: false,
      overdueLabel: null, needsAttention: false }
  }
  const state = previousState ? 'mismatch' : report?.state ?? null
  const finishedAt = report?.finished_at ?? null
  const { isOverdue, overdueLabel } = computeOverdue(finishedAt)
  const reasons = Array.from(new Set((report?.markets ?? []).flatMap(m => m.reasons ?? [])))
  return {
    state, previousState, finishedAt, reasons, isOverdue, overdueLabel,
    needsAttention: state === 'unavailable' || state === 'mismatch' || state === 'incomplete' || isOverdue,
  }
}
