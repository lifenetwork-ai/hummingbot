import { useState } from 'react'
import { summarizeReconciliation } from '../../shared/utils/reconciliation'
import { notify } from '../../core/feedback/notify'
import { useOptionalReconciliationContext } from './useReconciliationOperation'

const DEFAULT_CHECK_BODY = {
  lookback_seconds: 3600,
  market: 'all' as const,
  max_orders: 100,
  max_pages: 5,
  pair: null,
}

/**
 * Acquires a read lease for GET /reconciliation and exposes a plain summary
 * plus a safe one-click trigger that pages (HomePage, OrdersPage) can compose
 * without cross-feature imports.
 */
export function useReconciliationQuickAction(active = true) {
  const reconciliation = useOptionalReconciliationContext(active)
  const [checkError, setCheckError] = useState<string | null>(null)

  const summary = summarizeReconciliation(reconciliation?.latest.data, reconciliation?.currentSessionId)
  const isChecking = Boolean(
    reconciliation?.submitting ||
      reconciliation?.receipt?.status === 'accepted' ||
      reconciliation?.receipt?.status === 'applying' ||
      summary.state === 'checking',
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
