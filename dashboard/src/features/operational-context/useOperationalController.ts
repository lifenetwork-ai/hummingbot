import { useEffect, useRef } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { adminInfiniteKey } from '../../core/api/infinite'
import { adminKeys } from '../../core/api/queries'
import { useTrackedReceipts } from '../../core/api/useTrackedReceipts'
import { deriveRecoveryFence } from './recovery-fence'
import { useAuth } from '../../core/auth/auth-context'
import { useAdminQuery } from '../../core/api/hooks'
import { deriveOperationalContext } from './context'

/** Called once by OperationalProvider; server state stays in the session QueryClient. */
export function useOperationalController() {
  const { identity } = useAuth()
  const client = useQueryClient()
  const status = useAdminQuery('getRuntimeStatus', {})
  const sessionId = status.data?.session?.id
  const version = status.data?.control_version
  const previous = useRef({ sessionId, version })
  useEffect(() => {
    // Supervisor commands have no browser receipt. Stop and the successor's
    // Start both change the previous session's history, even on a pinned page.
    const last = previous.current
    previous.current = { sessionId, version }
    if (last.sessionId && (last.sessionId !== sessionId || last.version !== version)) {
      const input = { path: { session_id: last.sessionId } }
      void client.invalidateQueries({ queryKey: adminKeys.query('getSessionConfiguration', input) })
      void client.invalidateQueries({ queryKey: adminInfiniteKey('getSessionEvents', input) })
    }
  }, [client, sessionId, version])
  const balances = useAdminQuery('getBalances', {})
  const recoveryReference = useTrackedReceipts().find((reference) => reference.kind === 'recovery')
  const inspectRecovery = identity?.permissions.manage_recovery === true ? recoveryReference : undefined
  const recoveryOperation = useAdminQuery('getRecoveryOperation', inspectRecovery ? { path: { operation_id: inspectRecovery.id } } : undefined)
  const recoveryLock = deriveRecoveryFence(inspectRecovery, { phase: recoveryOperation.isError ? 'error' : recoveryOperation.isPending ? 'loading' : 'ready', data: recoveryOperation.data })
  const model = deriveOperationalContext({
    identity,
    status: { phase: status.isError ? 'error' : status.isPending ? 'loading' : 'ready',
      data: status.data, error: status.error, refreshing: status.isFetching },
    balances: { phase: balances.isError ? 'error' : balances.isPending ? 'loading' : 'ready',
      data: balances.data, error: balances.error, refreshing: balances.isFetching },
  })
  const blocked = { allowed: false, reasonCode: 'recovery_in_progress', detail: recoveryLock.detail }
  return { ...model, ...(inspectRecovery ? { recoveryLock, refreshRecoveryOperation: async () => { await recoveryOperation.refetch() } } : {}),
    statusUpdatedAt: status.dataUpdatedAt,
    actions: { ...model.actions, start: recoveryLock.active ? blocked : model.actions.start, switch: recoveryLock.active ? blocked : model.actions.switch },
    refreshStatus: status.refetch, refreshBalances: balances.refetch }
}
