import type { RecoveryDecision, RecoveryOperation } from './recovery'
import type { RearmOverview } from './rearm'
import { rearmComplete } from './rearm'
import type { DrawdownValuation } from './rearm-presentation'
import { deriveDrawdownValuation } from './rearm-presentation'

export type RearmViewModel = {
  hasAccess: boolean
  summary?: RearmOverview | null
  operation?: RecoveryOperation
  checkDecision: RecoveryDecision
  reviewDecision: RecoveryDecision
  canRetryCheck: boolean
  canRetryRearm: boolean
  isChecking: boolean
  isRearming: boolean
  checkError?: string
  rearmError?: string
  stage: string
  rearmed: boolean
  blockers: RearmOverview['blockers']
  valuation: DrawdownValuation | null
  previewValid: boolean
  previewSecondsRemaining: number
}

export function deriveRearmViewModel(input: {
  permission: boolean
  summary?: RearmOverview | null
  operation?: RecoveryOperation
  checkDecision: RecoveryDecision
  reviewDecision: RecoveryDecision
  canRetryCheck: boolean
  canRetryRearm: boolean
  isChecking: boolean
  isRearming: boolean
  checkError?: string
  rearmError?: string
  now: number
}): RearmViewModel {
  const { operation, summary } = input
  const stage = operation?.stage ?? 'initial'
  const expiresAt = Date.parse(operation?.expires_at ?? '')
  const previewValid = operation?.action === 'drawdown_rearm_check' &&
    Number.isFinite(expiresAt) && expiresAt > input.now
  return {
    hasAccess: input.permission,
    summary,
    operation,
    checkDecision: input.checkDecision,
    reviewDecision: input.reviewDecision,
    canRetryCheck: input.canRetryCheck,
    canRetryRearm: input.canRetryRearm,
    isChecking: input.isChecking,
    isRearming: input.isRearming,
    checkError: input.checkError,
    rearmError: input.rearmError,
    stage,
    rearmed: rearmComplete(operation),
    // A blocked receipt owns the blockers; otherwise the overview lists availability blockers.
    // After a verified re-arm the overview reports the (now inactive) scope, which is not a blocker to show.
    blockers: rearmComplete(operation) ? []
      : operation?.blockers?.length ? operation.blockers
        : summary?.blockers ?? [],
    valuation: deriveDrawdownValuation(operation),
    previewValid,
    previewSecondsRemaining: previewValid ? Math.ceil((expiresAt - input.now) / 1000) : 0,
  }
}
