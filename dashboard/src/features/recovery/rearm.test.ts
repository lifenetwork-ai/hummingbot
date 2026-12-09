import { describe, expect, it } from 'vitest'
import type { ReadResponse } from '../../core/api/admin'
import { rearmComplete, rearmEntry, rearmRelevant, rearmReview, type RearmOperation, type RearmOverview } from './rearm'

const overview = { halted: true, check_available: true, reset_available: false, blockers: [], cause: null, operation: null, control_version: 4 } as RearmOverview
const status = { desired_state: 'stopped', control_version: 4, acknowledged_version: 4,
  observed_session: null } as ReadResponse<'getRuntimeStatus'>
const operation = { action: 'drawdown_rearm_check', status: 'succeeded', stage: 'review_required', can_recover: true,
  confirmation_token: 'private', expires_at: new Date(10_000).toISOString(), trading_state: 'stopped' } as RearmOperation
const input = { permission: true, overview, status, statusFresh: true }

describe('drawdown re-arm decisions', () => {
  it('allows Check when the backend reports re-arm availability on an acknowledged Stop', () => {
    expect(rearmEntry({ ...input, operationPending: false })).toEqual({ allowed: true })
  })

  it('requires reset availability and a reviewable drawdown receipt before re-arm', () => {
    const reviewable = { ...overview, reset_available: true }
    expect(rearmReview({ ...input, overview: reviewable, operation, now: 1_000 })).toEqual({ allowed: true })
    expect(rearmReview({ ...input, operation, now: 1_000 }).reason).toBe('rearm_unavailable')
    expect(rearmReview({ ...input, overview: reviewable, operation: undefined, now: 1_000 }).reason).toBe('rearm_check_not_reviewable')
    expect(rearmReview({ ...input, overview: reviewable, operation: { ...operation, can_recover: false }, now: 1_000 }).reason).toBe('rearm_check_not_reviewable')
    expect(rearmReview({ ...input, overview: reviewable, operation: { ...operation, action: 'recovery_check' as const }, now: 1_000 }).reason).toBe('rearm_check_not_reviewable')
    expect(rearmReview({ ...input, overview: reviewable, operation, now: 10_000 }).reason).toBe('preview_expired')
    expect(rearmReview({ ...input, overview: reviewable, operation: { ...operation, trading_state: 'stopped' as const }, now: 1_000 }).allowed).toBe(true)
  })

  it.each([
    { permission: false },
    { overview: undefined },
    { statusFresh: false },
    { status: { ...status, acknowledged_version: 3 } },
    { status: { ...status, desired_state: 'running' as const } },
  ])('retains safety fences for %j', (override) => {
    expect(rearmEntry({ ...input, ...override, operationPending: false }).allowed).toBe(false)
    expect(rearmReview({ ...input, ...override, operation, now: 1_000 }).allowed).toBe(false)
  })

  it('keeps Check and review locked while another recovery operation is pending or shutdown is verifying', () => {
    expect(rearmEntry({ ...input, operationPending: true }).reason).toBe('rearm_in_progress')
    const waiting = { ...status, recovery: { halted: true, next_action: 'wait' } } as ReadResponse<'getRuntimeStatus'>
    expect(rearmEntry({ ...input, status: waiting, operationPending: false }).reason).toBe('shutdown_verification_pending')
    expect(rearmReview({ ...input, status: waiting, operation, now: 1_000 }).reason).toBe('shutdown_verification_pending')
  })

  it('treats only a succeeded drawdown_rearm receipt with stage rearmed as complete', () => {
    const rearmOperation = { ...operation, action: 'drawdown_rearm' as const, confirmation_token: null, expires_at: null, stage: 'rearmed', can_recover: false }
    expect(rearmComplete(rearmOperation)).toBe(true)
    expect(rearmComplete({ ...rearmOperation, status: 'failed' })).toBe(false)
    expect(rearmComplete({ ...rearmOperation, stage: 'blocked' })).toBe(false)
    expect(rearmComplete(operation)).toBe(false)
    expect(rearmComplete(undefined)).toBe(false)
  })

  it('shows the re-arm panel only for a drawdown breach on the reviewed scope or an in-flight re-arm receipt', () => {
    const breachCause = (code: string) => ({ current_reason_code: code }) as RearmOverview['cause']
    expect(rearmRelevant({ ...overview, cause: breachCause('drawdown_global_limit') }, undefined)).toBe(true)
    expect(rearmRelevant({ ...overview, cause: breachCause('drawdown_controller_limit') }, undefined)).toBe(true)
    // Technical stops, other risk stops and clean states stay hidden.
    expect(rearmRelevant({ ...overview, cause: breachCause('recovery_risk_stop') }, undefined)).toBe(false)
    expect(rearmRelevant(overview, undefined)).toBe(false)
    expect(rearmRelevant(undefined, undefined)).toBe(false)
    // An in-flight or recent re-arm receipt keeps the panel visible regardless of the overview.
    expect(rearmRelevant(overview, { ...operation, action: 'drawdown_rearm_check' as const })).toBe(true)
    expect(rearmRelevant(overview, { ...operation, action: 'drawdown_rearm' as const })).toBe(true)
    // Technical recovery actions do not open the re-arm panel.
    expect(rearmRelevant(overview, { ...operation, action: 'recovery_check' as const })).toBe(false)
    expect(rearmRelevant(overview, { ...operation, action: 'recovery_reset' as const })).toBe(false)
  })
})
