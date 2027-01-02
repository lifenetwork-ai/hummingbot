import { useState } from 'react'
import { Link } from '@tanstack/react-router'
import { AlertTriangle, CheckCircle2, ChevronDown, Info, RefreshCw } from 'lucide-react'
import { Badge } from '../../shared/components/Badge'
import { Button } from '../../shared/components/Button'
import { cn } from '../../shared/utils/cn'
import { formatUtcDateTime } from '../../shared/utils/dateTime'
import { humanizeReasonCode } from '../../shared/utils/glossary'
import { useReconciliationQuickAction } from './useReconciliationQuickAction'

export function ReconciliationQuickButton({
  active = true,
  compact = false,
}: {
  active?: boolean
  compact?: boolean
}) {
  const { available, isChecking, canRequest, pendingRetry, lockReason, requestCheck } =
    useReconciliationQuickAction(active)
  if (!available) return null

  return (
    <Button
      size="sm"
      variant="secondary"
      disabled={!canRequest && !pendingRetry}
      title={
        lockReason ??
        'Safe read-only check: compares local bot orders and positions against OKX without placing or canceling orders.'
      }
      onClick={() => {
        void requestCheck(pendingRetry)
      }}
      className={compact ? 'h-8 px-3 text-xs' : undefined}
    >
      <RefreshCw size={13} className={isChecking ? 'animate-spin' : undefined} aria-hidden="true" />
      <span>
        {isChecking
          ? 'Checking...'
          : pendingRetry
            ? 'Retry Reconciliation'
            : 'Request Reconciliation'}
      </span>
    </Button>
  )
}

/**
 * Compact 1-row reconciliation strip ("alert first, click for details").
 */
export function ReconciliationAlertStrip({
  active = true,
  alwaysShowOnOrders = false,
  incidentBundleAction,
}: {
  active?: boolean
  alwaysShowOnOrders?: boolean
  incidentBundleAction?: React.ReactNode
}) {
  const [expanded, setExpanded] = useState(false)
  const {
    summary,
    isChecking,
    canRequest,
    pendingRetry,
    lockReason,
    checkError,
    requestCheck,
    hasLoaded,
  } = useReconciliationQuickAction(active)

  if (!active || !hasLoaded) return null
  if (!alwaysShowOnOrders && !summary.needsAttention && !checkError) return null

  const firstHumanized = summary.reasons[0] ? humanizeReasonCode(summary.reasons[0]) : null

  if (!summary.needsAttention && !checkError && summary.state === 'matched' && !isChecking) {
    return (
      <div className="flex flex-wrap items-center justify-between gap-2.5 rounded-card border border-app-border bg-app-surface px-3.5 py-2 text-xs">
        <div className="flex flex-wrap items-center gap-2 text-app-muted">
          <CheckCircle2 size={14} className="shrink-0 text-app-success" aria-hidden="true" />
          <span className="font-semibold text-app-text">Exchange Reconciliation</span>
          <Badge tone="success" size="sm">{summary.state}</Badge>
          {summary.finishedAt && (
            <span className="font-mono text-2xs">{formatUtcDateTime(summary.finishedAt)}</span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            variant="secondary"
            disabled={!canRequest && !pendingRetry}
            title={lockReason ?? 'Safe read-only check against OKX (no orders placed or canceled).'}
            onClick={() => {
              void requestCheck(pendingRetry)
            }}
          >
            <RefreshCw size={13} className={isChecking ? 'animate-spin' : undefined} aria-hidden="true" />
            <span>{isChecking ? 'Checking...' : 'Request Reconciliation'}</span>
          </Button>
          <Link to="/activity" className="text-xs font-semibold text-app-action hover:underline">
            History →
          </Link>
        </div>
      </div>
    )
  }

  const isErrorTone = summary.state === 'mismatch' || Boolean(checkError)
  const historicalOnly = summary.previousState && summary.state === 'not_checked' && !isChecking && !isErrorTone
  const StatusIcon = historicalOnly ? Info : AlertTriangle
  const stateLabel =
    isChecking
      ? 'Reconciliation in progress'
      : summary.previousState
        ? summary.state === 'mismatch'
          ? 'Previous session check found differences with OKX'
          : `Current session not checked · Previous session ${summary.previousState}`
      : summary.state === 'unavailable'
        ? 'Reconciliation unavailable'
        : summary.state === 'mismatch'
          ? 'Reconciliation found differences with OKX'
          : summary.state === 'incomplete'
            ? 'Reconciliation incomplete'
            : summary.state === 'matched'
              ? 'Reconciliation matched'
              : summary.state === 'not_checked'
                ? 'Reconciliation not run yet'
                : 'Reconciliation status unknown'
  const titleText = summary.isOverdue && summary.overdueLabel
    ? `${stateLabel} · Last check ${summary.overdueLabel}`
    : stateLabel

  return (
    <div
      role={isErrorTone ? 'alert' : 'status'}
      className={cn(
        'rounded-card border px-3.5 py-2 text-xs transition-colors',
        isErrorTone
          ? 'border-app-danger/40 bg-app-danger/10'
          : historicalOnly ? 'border-app-border bg-app-surface' : 'border-app-warning/35 bg-app-warning/10',
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <button
          type="button"
          onClick={() => setExpanded((prev) => !prev)}
          aria-expanded={expanded}
          className="flex min-w-0 flex-1 items-center gap-2 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action rounded-sm"
        >
          <StatusIcon
            size={14}
            className={cn('shrink-0', isErrorTone ? 'text-app-danger' : historicalOnly ? 'text-app-muted' : 'text-app-warning')}
            aria-hidden="true"
          />
          <span className="font-semibold text-app-text">{titleText}</span>
          <span className="inline-flex items-center gap-0.5 text-2xs font-medium text-app-muted hover:text-app-text">
            <span>{expanded ? 'Hide details' : 'Details'}</span>
            <ChevronDown
              size={12}
              className={cn('transition-transform', expanded && 'rotate-180')}
              aria-hidden="true"
            />
          </span>
        </button>

        <div className="flex shrink-0 flex-wrap items-center gap-2">
          <Button
            size="sm"
            variant="secondary"
            disabled={!canRequest && !pendingRetry}
            title={lockReason ?? 'Safe read-only check against OKX (no orders placed or canceled).'}
            onClick={() => {
              void requestCheck(pendingRetry)
            }}
            className="h-auto px-2.5 py-1 text-xs"
          >
            <RefreshCw size={12} className={isChecking ? 'animate-spin' : undefined} aria-hidden="true" />
            <span>
              {isChecking
                ? 'Checking...'
                : pendingRetry
                  ? 'Retry'
                  : 'Request Reconciliation'}
            </span>
          </Button>
          <Link to="/activity" className="text-xs font-semibold text-app-action hover:underline">
            Activity →
          </Link>
        </div>
      </div>

      {expanded && (
        <div className="mt-2.5 space-y-1.5 border-t border-app-border/50 pt-2.5 text-xs leading-relaxed">
          <p className="text-app-text">
            {firstHumanized
              ? `${firstHumanized.label}: ${firstHumanized.summary}`
              : 'Stored reconciliation reports describe the time a check ran. Request a fresh check to compare with current exchange data.'}
          </p>
          <p className="text-2xs text-app-muted">
            Safe read-only check: compares venue orders and positions without placing or canceling orders.
            {summary.finishedAt ? ` Last stored check: ${formatUtcDateTime(summary.finishedAt)}.` : ''}
          </p>
          {checkError && <p className="font-medium text-app-danger">{checkError}</p>}
          {incidentBundleAction && <div className="pt-1">{incidentBundleAction}</div>}
        </div>
      )}
    </div>
  )
}
