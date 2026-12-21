import { useState } from 'react'
import { notify } from '../../core/feedback/notify'
import { useOptionalReconciliationContext } from './useReconciliationOperation'

const DEFAULT_CHECK_BODY = {
  lookback_seconds: 3600,
  market: 'all' as const,
  max_orders: 100,
  max_pages: 5,
  pair: null,
}

const OVERDUE_THRESHOLD_MS = 24 * 60 * 60 * 1000

export interface ReconciliationSummaryData {
  state: string | null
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

/**
 * Acquires a read lease for GET /reconciliation and exposes a plain summary
 * plus a safe one-click trigger that pages (HomePage, OrdersPage) can compose
 * without cross-feature imports.
 */
export function useReconciliationQuickAction(active = true) {
  const reconciliation = useOptionalReconciliationContext(active)
  const [checkError, setCheckError] = useState<string | null>(null)

  const report = reconciliation?.latest.data?.report
  const state = report?.state ?? null
  const finishedAt = report?.finished_at ?? null
  const reasons = (report?.markets ?? []).flatMap((m) => m.reasons ?? [])
  const uniqueReasons = Array.from(new Set(reasons))
  const { isOverdue, overdueLabel } = computeOverdue(finishedAt)

  const needsAttention =
    state === 'unavailable' ||
    state === 'mismatch' ||
    state === 'incomplete' ||
    isOverdue

  const isChecking = Boolean(
    reconciliation?.submitting ||
      reconciliation?.receipt?.status === 'accepted' ||
      reconciliation?.receipt?.status === 'applying' ||
      state === 'checking',
  )

  const canRequest = Boolean(
    reconciliation &&
      reconciliation.access.allowed &&
      reconciliation.latest.isSuccess &&
      !reconciliation.pendingRetry &&
      !isChecking,
  )

  const requestCheck = async (retry = false) => {
    if (!reconciliation) return
    setCheckError(null)
    notify.loading('Submitting exchange reconciliation check...', { id: 'recon-quick-check' })
    try {
      if (retry) await reconciliation.retryPending()
      else await reconciliation.check(DEFAULT_CHECK_BODY)
      notify.success('Reconciliation check started', {
        id: 'recon-quick-check',
        description: 'Safe read-only verification against OKX is in progress.',
      })
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Reconciliation check could not be submitted.'
      setCheckError(message)
      notify.dismiss('recon-quick-check')
    }
  }

  const summary: ReconciliationSummaryData = {
    state,
    finishedAt,
    isOverdue,
    overdueLabel,
    reasons: uniqueReasons,
    needsAttention,
  }

  return {
    available: Boolean(reconciliation),
    summary,
    isChecking,
    canRequest,
    pendingRetry: Boolean(reconciliation?.pendingRetry),
    lockReason: !reconciliation
      ? 'Reconciliation service unavailable'
      : !reconciliation.access.allowed
        ? reconciliation.access.reasonCode ?? 'Reconciliation permission required'
        : !reconciliation.latest.isSuccess
          ? 'Waiting for latest reconciliation status'
          : null,
    checkError,
    requestCheck,
    hasLoaded: Boolean(reconciliation?.latest.isSuccess),
  }
}
