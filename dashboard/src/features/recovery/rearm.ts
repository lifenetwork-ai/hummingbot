import type { ReadResponse } from '../../core/api/admin'
import type { components } from '../../core/api/schema'
import type { RecoveryDecision, RecoveryOperation } from './recovery'

/** GET /risk/drawdown — Demo drawdown re-arm prerequisites and latest review. */
export type RearmOverview = ReadResponse<'getDrawdownRearm'>
export type RearmOperation = RecoveryOperation

/** Actions handled by the reviewed drawdown re-arm API (OKX Demo). */
export const REARM_ACTIONS: ReadonlySet<RecoveryOperation['action']> = new Set(['drawdown_rearm_check', 'drawdown_rearm'])
export const REARM_CHECK_ACTION = 'drawdown_rearm_check' as const
export const REARM_CONFIRM_ACTION = 'drawdown_rearm' as const
export const REARM_REVIEW_STAGE = 'review_required' as const
export const REARM_COMPLETE_STAGE = 'rearmed' as const

export function isRearmOperation(operation: RecoveryOperation | undefined | null): boolean {
  return Boolean(operation && REARM_ACTIONS.has(operation.action))
}

function stopAcknowledged(status: ReadResponse<'getRuntimeStatus'>): boolean {
  const session = status.observed_session
  return status.desired_state === 'stopped' && status.acknowledged_version >= status.control_version &&
    (!session || session.status === 'stopped' || session.status === 'expired')
}

/** Availability of POST /risk/drawdown/check, mirroring the backend's re-arm blockers. */
export function rearmEntry(input: {
  permission: boolean
  overview: RearmOverview | undefined
  status: ReadResponse<'getRuntimeStatus'> | undefined
  statusFresh: boolean
  operationPending: boolean
}): RecoveryDecision {
  if (!input.permission) return { allowed: false, reason: 'permission_required' }
  if (!input.overview) return { allowed: false, reason: 'rearm_unavailable' }
  if (input.operationPending) return { allowed: false, reason: 'rearm_in_progress' }
  if (!input.statusFresh || !input.status) return { allowed: false, reason: 'status_unavailable' }
  if (input.status.recovery?.next_action === 'wait') return { allowed: false, reason: 'shutdown_verification_pending' }
  if (!stopAcknowledged(input.status)) return { allowed: false, reason: 'stop_acknowledgement_required' }
  if (!input.overview.check_available) return { allowed: false, reason: 'check_unavailable' }
  return { allowed: true }
}

/** Reviewability of a completed drawdown check receipt before POST /risk/drawdown/rearm. */
export function rearmReview(input: {
  permission: boolean
  overview: RearmOverview | undefined
  status: ReadResponse<'getRuntimeStatus'> | undefined
  statusFresh: boolean
  operation: RearmOperation | undefined
  now?: number
}): RecoveryDecision {
  const { operation } = input
  if (!input.permission) return { allowed: false, reason: 'permission_required' }
  if (!input.overview) return { allowed: false, reason: 'rearm_unavailable' }
  if (!input.statusFresh || !input.status) return { allowed: false, reason: 'status_unavailable' }
  if (input.status.recovery?.next_action === 'wait') return { allowed: false, reason: 'shutdown_verification_pending' }
  if (!stopAcknowledged(input.status)) return { allowed: false, reason: 'stop_acknowledgement_required' }
  if (!input.overview.reset_available) return { allowed: false, reason: 'rearm_unavailable' }
  if (!operation || operation.action !== REARM_CHECK_ACTION || operation.status !== 'succeeded' ||
      operation.stage !== REARM_REVIEW_STAGE || !operation.can_recover || !operation.confirmation_token || !operation.expires_at) {
    return { allowed: false, reason: 'rearm_check_not_reviewable' }
  }
  const expiresAt = Date.parse(operation.expires_at)
  if (!Number.isFinite(expiresAt) || expiresAt <= (input.now ?? Date.now())) return { allowed: false, reason: 'preview_expired' }
  if (operation.trading_state !== 'stopped') return { allowed: false, reason: 'trading_not_stopped' }
  return { allowed: true }
}

/** A verified re-arm receipt keeps limits, peaks and history, and leaves trading stopped. */
export function rearmComplete(operation: RearmOperation | undefined): boolean {
  return operation?.action === REARM_CONFIRM_ACTION && operation.status === 'succeeded' && operation.stage === REARM_COMPLETE_STAGE
}

export function rearmOperationPending(operation: RearmOperation | undefined): boolean {
  return operation?.status === 'accepted' || operation?.status === 'applying'
}

/** Reason codes of the drawdown stops the reviewed re-arm API covers (OKX Demo). */
const REARM_BREACH_REASONS: ReadonlySet<string> = new Set(['drawdown_controller_limit', 'drawdown_global_limit'])

/**
 * The re-arm panel is only relevant to an active/recent drawdown breach on the
 * re-arm scope, or an in-flight re-arm receipt. Hiding it otherwise keeps the
 * recovery tab free of permanently-blocked Demo-only blockers.
 */
export function rearmRelevant(overview: RearmOverview | undefined, operation: RearmOperation | undefined): boolean {
  if (isRearmOperation(operation)) return true
  const reason = overview?.cause?.current_reason_code
  return Boolean(reason && REARM_BREACH_REASONS.has(reason))
}

export type RearmBlocker = components['schemas']['RecoveryBlockerOutput']
