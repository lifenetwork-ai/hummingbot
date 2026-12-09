import { useEffect, useMemo, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useAuth } from '../../core/auth/auth-context'
import { ApiError } from '../../core/api/client'
import { useApiSessionScope } from '../../core/api/ApiSessionContext'
import { useAdminMutation } from '../../core/api/hooks'
import { adminKeys, adminQueryOptions, receiptFinished } from '../../core/api/queries'
import { useAdminApi } from '../../core/api/ApiContext'
import { invalidateAfterMutation, invalidateAfterReceipt } from '../../core/api/invalidation'
import { acceptedReceiptReference, rememberAcceptedReceipt } from '../../core/api/receipt-tracking'
import { trustedBotId } from '../../core/api/trustedBotId'
import type { WriteInput } from '../../core/api/admin'
import { deriveFormFeedback } from '../../core/api/operation-feedback'
import { useTrackedReceipts } from '../../core/api/useTrackedReceipts'
import { useOperationalContext } from '../operational-context/useOperationalContext'
import { rearmEntry, rearmOperationPending, rearmReview } from './rearm'
import { useSafeRecoveryReceipt } from './receipt-query'
import { useObservationTime } from '../../shared/utils/useObservationTime'
import { deriveRearmViewModel } from './rearm-view-model'

function newKey() { return crypto.randomUUID() }
function hideConfirmationToken<T extends { confirmation_token: string | null }>(operation: T): T {
  return { ...operation, confirmation_token: null }
}
function outcomeMayBeUnknown(error: unknown): boolean {
  if (!(error instanceof ApiError)) return true
  return error.status === 408 || error.status >= 500 || error.retry === 'same_request' || error.retry === 'wait'
}

/** Reviewed drawdown re-arm controller. Confirmation tokens stay in private refs and are never journaled. */
export function useDrawdownRearmController(active: boolean, activate: () => () => void) {
  const { identity } = useAuth()
  const operational = useOperationalContext()
  const api = useAdminApi()
  const permission = Boolean(identity?.permissions.manage_recovery)
  const overviewOptions = useMemo(() => adminQueryOptions(api, 'getDrawdownRearm', {}), [api])
  const overview = useQuery({
    ...overviewOptions,
    queryFn: async ({ signal }) => {
      const response = await api.read('getDrawdownRearm', {}, signal)
      return { ...response, operation: response.operation ? hideConfirmationToken(response.operation) : null }
    },
    enabled: permission && active,
  })
  const status = operational.status
  const now = useObservationTime(active)
  const refreshStatus = operational.refreshStatus
  const rearmMutation = useAdminMutation('confirmDrawdownRearm')
  const client = useQueryClient()
  const apiSession = useApiSessionScope()
  const scope = `${apiSession?.apiBaseUrl ?? ''}\0${apiSession?.principalId ?? ''}\0${operational.botId ?? ''}`
  const operationScope = `${scope}\0${permission ? 'manage_recovery' : 'permission_revoked'}\0rearm`
  const scopeRef = useRef(operationScope)
  const previousScope = useRef(operationScope)
  const scopeGeneration = useRef(0)
  const mounted = useRef(true)
  const permissionRef = useRef(Boolean(identity?.permissions.manage_recovery))
  scopeRef.current = operationScope
  permissionRef.current = Boolean(identity?.permissions.manage_recovery)
  const trackedReceipts = useTrackedReceipts()
  const latestTrackedRecovery = trackedReceipts.find((receipt) => receipt.kind === 'recovery')
  const latestTrackedRecoveryId = latestTrackedRecovery?.id
  const confirmationToken = useRef<{ id: string; token: string }>()
  const dismissedTrackedRecoveryId = useRef<string>()
  const checkBusy = useRef(false)
  const checkMutation = useMutation({
    mutationKey: ['admin', 'checkDrawdownRearm'],
    mutationFn: async (input: WriteInput<'checkDrawdownRearm'>) => {
      const submittedScope = scopeRef.current
      const submittedGeneration = scopeGeneration.current
      const response = await api.mutate('checkDrawdownRearm', input)
      const stillAuthorized = permissionRef.current && scopeRef.current === submittedScope &&
        scopeGeneration.current === submittedGeneration
      if (stillAuthorized && response.confirmation_token) confirmationToken.current = { id: response.id, token: response.confirmation_token }
      const botId = trustedBotId(client)
      const receiptScope = apiSession?.apiBaseUrl && apiSession.principalId && botId
        ? { apiBaseUrl: apiSession.apiBaseUrl, principalId: apiSession.principalId, botId } : undefined
      const receipt = acceptedReceiptReference('checkDrawdownRearm', response)
      if (stillAuthorized && receipt) rememberAcceptedReceipt(receiptScope, receipt)
      return hideConfirmationToken(response)
    },
    retry: false, gcTime: 0, networkMode: 'always',
    onSuccess: () => { void invalidateAfterMutation(client, 'checkDrawdownRearm') },
  })
  const submitCheck = async (input: WriteInput<'checkDrawdownRearm'>) => {
    if (checkBusy.current) throw new Error('A request is already pending; follow its receipt before submitting again')
    checkBusy.current = true
    try { return await checkMutation.mutateAsync(input) }
    finally { checkBusy.current = false }
  }
  const [checkId, setCheckId] = useState<string>()
  const [rearmId, setRearmId] = useState<string>()
  const checkIdRef = useRef(checkId)
  checkIdRef.current = checkId
  const [checkedVersion, setCheckedVersion] = useState<number>()
  const actionBusy = useRef(false)
  const [preflightAction, setPreflightAction] = useState<'check' | 'rearm' | null>(null)
  const pendingCheck = useRef<WriteInput<'checkDrawdownRearm'>>()
  const pendingRearm = useRef<Parameters<typeof rearmMutation.mutateAsync>[0]>()
  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
    }
  }, [])
  const assertPermission = () => {
    if (!permissionRef.current) throw new Error('permission_required')
  }
  const assertScope = (startedIn: string, generation: number) => {
    if (!mounted.current || scopeRef.current !== startedIn || scopeGeneration.current !== generation) {
      throw new Error('recovery_session_changed')
    }
  }
  useEffect(() => {
    if (previousScope.current === operationScope) return
    previousScope.current = operationScope
    scopeGeneration.current += 1
    pendingCheck.current = undefined
    pendingRearm.current = undefined
    confirmationToken.current = undefined
    setCheckId(undefined)
    setRearmId(undefined)
    setCheckedVersion(undefined)
    dismissedTrackedRecoveryId.current = undefined
  }, [operationScope])
  const checkReceipt = useSafeRecoveryReceipt(api, checkId, permission, (token, operationId) => {
    if (checkIdRef.current === operationId) confirmationToken.current = { id: operationId, token }
  }, ['drawdown-rearm'])
  const rearmReceipt = useSafeRecoveryReceipt(api, rearmId, permission, undefined, ['drawdown-rearm'])
  const observedCheckReceipt = useRef<unknown>()
  const observedRearmReceipt = useRef<unknown>()
  useEffect(() => {
    const checkFinished = checkReceipt.data && observedCheckReceipt.current !== checkReceipt.data && receiptFinished('getRecoveryOperation', checkReceipt.data)
    const rearmFinished = rearmReceipt.data && observedRearmReceipt.current !== rearmReceipt.data && receiptFinished('getRecoveryOperation', rearmReceipt.data)
    if (checkFinished) observedCheckReceipt.current = checkReceipt.data
    if (rearmFinished) observedRearmReceipt.current = rearmReceipt.data
    if (checkFinished || rearmFinished) {
      void invalidateAfterReceipt(client, 'getRecoveryOperation')
    }
  }, [checkReceipt.data, client, rearmReceipt.data])
  useEffect(() => {
    if (permission && !checkId && !rearmId && latestTrackedRecoveryId && latestTrackedRecoveryId !== dismissedTrackedRecoveryId.current) setCheckId(latestTrackedRecoveryId)
  }, [checkId, permission, rearmId, latestTrackedRecoveryId])
  // Tracked recovery receipts may belong to the technical recovery flow. Only
  // re-arm actions belong to this controller; release anything else.
  useEffect(() => {
    if (checkId && checkId === latestTrackedRecoveryId && checkReceipt.data?.id === checkId &&
        !(checkReceipt.data.action === 'drawdown_rearm_check' || checkReceipt.data.action === 'drawdown_rearm')) {
      dismissedTrackedRecoveryId.current = latestTrackedRecoveryId
      setCheckId(undefined)
      setCheckedVersion(undefined)
    }
  }, [checkId, checkReceipt.data, latestTrackedRecoveryId])
  useEffect(() => {
    const expiresAt = Date.parse(checkReceipt.data?.expires_at ?? '')
    if (!confirmationToken.current || confirmationToken.current.id !== checkId || !Number.isFinite(expiresAt)) return
    const timeout = window.setTimeout(() => {
      if (Date.now() < expiresAt) return
      confirmationToken.current = undefined
      if (!pendingRearm.current) {
        setCheckId(undefined)
        setCheckedVersion(undefined)
      }
    }, Math.max(0, expiresAt - Date.now()))
    return () => window.clearTimeout(timeout)
  }, [checkId, checkReceipt.data?.expires_at])
  const operation = rearmReceipt.data ?? checkReceipt.data ?? overview.data?.operation ?? undefined
  const publicOperation = operation ? { ...operation, confirmation_token: null } : undefined
  const publicOverview = overview.data ? { ...overview.data,
    operation: overview.data.operation ? { ...overview.data.operation, confirmation_token: null } : null,
  } : undefined
  const pending = checkMutation.isPending || rearmMutation.isPending || Boolean(pendingCheck.current || pendingRearm.current || actionBusy.current) || rearmOperationPending(operation)
  const pendingOperationLock = Boolean(pendingCheck.current || pendingRearm.current || checkMutation.isPending || rearmMutation.isPending || actionBusy.current)

  const check = async () => {
    assertPermission()
    if (actionBusy.current) throw new Error('A re-arm action is already in progress')
    actionBusy.current = true
    setPreflightAction('check')
    try {
      const startedIn = scopeRef.current
      const generation = scopeGeneration.current
      if (pendingCheck.current || pendingRearm.current) throw new Error('A re-arm request has an unknown outcome; retry the same request first')
      // Read status immediately before submission so the request pins the current control version.
      const fresh = await refreshStatus()
      assertPermission()
      assertScope(startedIn, generation)
      const currentOverview = await api.read('getDrawdownRearm', {})
      assertPermission()
      assertScope(startedIn, generation)
      client.setQueryData(adminKeys.query('getDrawdownRearm', {}), {
        ...currentOverview,
        operation: currentOverview.operation ? hideConfirmationToken(currentOverview.operation) : null,
      })
      const decision = rearmEntry({ permission: permissionRef.current, overview: currentOverview, status: fresh.data,
        statusFresh: fresh.isSuccess, operationPending: pending })
      if (!decision.allowed || !fresh.data) throw new Error(decision.reason ?? 'rearm_check_unavailable')
      const input = { body: { expected_version: fresh.data.control_version }, idempotencyKey: newKey() }
      pendingCheck.current = input
      let receipt
      try { receipt = await submitCheck(input) }
      catch (error) {
        if (scopeRef.current === startedIn && scopeGeneration.current === generation && pendingCheck.current?.idempotencyKey === input.idempotencyKey && !outcomeMayBeUnknown(error)) pendingCheck.current = undefined
        throw error
      }
      assertScope(startedIn, generation)
      if (pendingCheck.current?.idempotencyKey === input.idempotencyKey) pendingCheck.current = undefined
      assertPermission()
      setRearmId(undefined)
      setCheckId(receipt.id)
      setCheckedVersion(fresh.data.control_version)
      return hideConfirmationToken(receipt)
    } finally {
      actionBusy.current = false
      setPreflightAction(null)
    }
  }

  const retryCheck = async () => {
    assertPermission()
    if (status.data?.recovery?.next_action === 'wait') throw new Error('shutdown_verification_pending')
    if (actionBusy.current) throw new Error('A re-arm action is already in progress')
    actionBusy.current = true
    setPreflightAction('check')
    try {
      const startedIn = scopeRef.current
      const generation = scopeGeneration.current
      if (!pendingCheck.current) throw new Error('No drawdown check with an unknown outcome is available to retry')
      const input = pendingCheck.current
      let receipt
      try { receipt = await submitCheck(input) }
      catch (error) {
        if (scopeRef.current === startedIn && scopeGeneration.current === generation && pendingCheck.current?.idempotencyKey === input.idempotencyKey && !outcomeMayBeUnknown(error)) pendingCheck.current = undefined
        throw error
      }
      assertScope(startedIn, generation)
      if (pendingCheck.current?.idempotencyKey === input.idempotencyKey) pendingCheck.current = undefined
      assertPermission()
      setCheckId(receipt.id)
      setCheckedVersion(input.body.expected_version)
      return hideConfirmationToken(receipt)
    } finally {
      actionBusy.current = false
      setPreflightAction(null)
    }
  }

  const confirmRearm = async () => {
    assertPermission()
    if (actionBusy.current) throw new Error('A re-arm action is already in progress')
    actionBusy.current = true
    setPreflightAction('rearm')
    try {
      const startedIn = scopeRef.current
      const generation = scopeGeneration.current
      if (pendingCheck.current || pendingRearm.current) throw new Error('A re-arm request has an unknown outcome; retry the same request first')
      if (!checkId) throw new Error('rearm_check_not_reviewable')
      const [freshStatus, freshOverview, freshCheck] = await Promise.all([
        refreshStatus(), overview.refetch(), checkReceipt.refetch(),
      ])
      assertPermission()
      assertScope(startedIn, generation)
      const reviewedCheck = freshCheck.data
      const token = reviewedCheck?.confirmation_token ?? (confirmationToken.current && reviewedCheck &&
        confirmationToken.current.id === reviewedCheck.id ? confirmationToken.current.token : undefined)
      const decision = rearmReview({ permission: permissionRef.current, overview: freshOverview.data, status: freshStatus.data,
        statusFresh: freshStatus.isSuccess, operation: reviewedCheck ? { ...reviewedCheck,
          confirmation_token: token ?? null } : undefined })
      if (!decision.allowed || !freshStatus.data || !token || !reviewedCheck) {
        confirmationToken.current = undefined
        setCheckId(undefined)
        throw new Error(decision.reason ?? 'rearm_preview_invalid')
      }
      if (freshOverview.data?.operation?.id && freshOverview.data.operation.id !== reviewedCheck.id) {
        confirmationToken.current = undefined
        setCheckId(undefined)
        throw new Error('recovery_preview_superseded')
      }
      // A check submitted by this controller pins the version it was reviewed
      // against. A review adopted from a tracked receipt does not know that
      // version; the backend only reports it reviewable while the check row's
      // expected_version still matches the current control version, so the
      // fresh observation is the correct pin there.
      const expectedVersion = checkedVersion ?? freshStatus.data.control_version
      if (freshStatus.data.control_version !== expectedVersion) {
        confirmationToken.current = undefined
        setCheckId(undefined)
        throw new Error('control_version_changed')
      }
      const input = { body: {
        expected_version: expectedVersion,
        check_id: reviewedCheck.id,
        confirmation_token: token,
      }, idempotencyKey: newKey() }
      pendingRearm.current = input
      let receipt
      try { receipt = await rearmMutation.mutateAsync(input) }
      catch (error) {
        if (scopeRef.current === startedIn && scopeGeneration.current === generation && pendingRearm.current?.idempotencyKey === input.idempotencyKey && !outcomeMayBeUnknown(error)) {
          pendingRearm.current = undefined
          confirmationToken.current = undefined
          setCheckId(undefined)
        }
        throw error
      }
      assertScope(startedIn, generation)
      if (pendingRearm.current?.idempotencyKey === input.idempotencyKey) pendingRearm.current = undefined
      assertPermission()
      confirmationToken.current = undefined
      setCheckId(undefined)
      setRearmId(receipt.id)
      return hideConfirmationToken(receipt)
    } finally {
      actionBusy.current = false
      setPreflightAction(null)
    }
  }

  const retryRearm = async () => {
    assertPermission()
    if (status.data?.recovery?.next_action === 'wait') throw new Error('shutdown_verification_pending')
    if (actionBusy.current) throw new Error('A re-arm action is already in progress')
    actionBusy.current = true
    setPreflightAction('rearm')
    try {
      const startedIn = scopeRef.current
      const generation = scopeGeneration.current
      if (!pendingRearm.current) throw new Error('No drawdown re-arm with an unknown outcome is available to retry')
      const input = pendingRearm.current
      let receipt
      try { receipt = await rearmMutation.mutateAsync(input) }
      catch (error) {
        if (scopeRef.current === startedIn && scopeGeneration.current === generation && pendingRearm.current?.idempotencyKey === input.idempotencyKey && !outcomeMayBeUnknown(error)) {
          pendingRearm.current = undefined
          confirmationToken.current = undefined
          setCheckId(undefined)
        }
        throw error
      }
      assertScope(startedIn, generation)
      if (pendingRearm.current?.idempotencyKey === input.idempotencyKey) pendingRearm.current = undefined
      assertPermission()
      setRearmId(receipt.id)
      return hideConfirmationToken(receipt)
    } finally {
      actionBusy.current = false
      setPreflightAction(null)
    }
  }

  const checkFeedback = deriveFormFeedback(checkMutation.error, 'recovery')
  const rearmFeedback = deriveFormFeedback(rearmMutation.error, 'recovery')
  const viewModel = deriveRearmViewModel({
    permission,
    summary: publicOverview,
    operation: publicOperation,
    checkDecision: rearmEntry({ permission, overview: overview.data, status: status.data,
      statusFresh: status.phase === 'ready', operationPending: pending }),
    reviewDecision: rearmReview({ permission, overview: overview.data, status: status.data,
      statusFresh: status.phase === 'ready', operation: checkReceipt.data ? { ...checkReceipt.data,
        confirmation_token: (confirmationToken.current?.id === checkReceipt.data.id ? confirmationToken.current.token : undefined) ?? checkReceipt.data.confirmation_token } : undefined, now }),
    canRetryCheck: Boolean(pendingCheck.current),
    canRetryRearm: Boolean(pendingRearm.current),
    isChecking: checkMutation.isPending || preflightAction === 'check',
    isRearming: rearmMutation.isPending || preflightAction === 'rearm',
    now,
  })
  return {
    activate,
    viewModel,
    overview: { data: publicOverview, error: overview.error, isLoading: overview.isLoading, isFetching: overview.isFetching, refetch: async () => {
      const { data, ...result } = await overview.refetch()
      return { ...result, data: data ? { ...data, operation: data.operation ? hideConfirmationToken(data.operation) : null } : undefined }
    } },
    status, operation: publicOperation,
    checkReceipt: { data: checkReceipt.data ? hideConfirmationToken(checkReceipt.data) : undefined, error: checkReceipt.error, isLoading: checkReceipt.isLoading, isFetching: checkReceipt.isFetching },
    rearmReceipt: { data: rearmReceipt.data ? hideConfirmationToken(rearmReceipt.data) : undefined, error: rearmReceipt.error, isLoading: rearmReceipt.isLoading, isFetching: rearmReceipt.isFetching },
    check, retryCheck, confirmRearm, retryRearm,
    canRetryCheck: Boolean(pendingCheck.current), canRetryRearm: Boolean(pendingRearm.current),
    access: { allowed: permission, detail: permission ? 'manage_recovery permission granted.' : 'Contact an administrator with manage_recovery permission to review the drawdown stop.' },
    feedback: { check: checkFeedback, rearm: rearmFeedback },
    checkAvailable: viewModel.checkDecision.allowed,
    reviewAvailable: viewModel.reviewDecision.allowed,
    operationPending: pending,
    lockSessionAndConnections: pending || pendingOperationLock,
    completed: viewModel.rearmed,
    refresh: async () => {
      const [rearm, runtime] = await Promise.all([
        overview.refetch(),
        refreshStatus(),
        checkId ? checkReceipt.refetch() : Promise.resolve(undefined),
        rearmId ? rearmReceipt.refetch() : Promise.resolve(undefined),
      ])
      return [{ ...rearm, data: rearm.data ? { ...rearm.data,
        operation: rearm.data.operation ? hideConfirmationToken(rearm.data.operation) : null } : undefined }, runtime] as const
    },
    refreshStatus,
  }
}
