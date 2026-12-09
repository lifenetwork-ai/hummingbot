import { AlertOctagon, CheckCircle2, Clock, Loader2, RefreshCw, ShieldAlert, ShieldCheck } from 'lucide-react'
import { useState } from 'react'
import type { RearmViewModel } from '../recovery/rearm-view-model'
import { Badge } from '../../shared/components/Badge'
import { Button } from '../../shared/components/Button'
import { Surface } from '../../shared/components/Surface'
import { DrawdownRearmDialog } from './DrawdownRearmDialog'

export interface DrawdownRearmViewProps {
  model: RearmViewModel
  onCheckRearm: () => Promise<unknown>
  onRetryCheck: () => Promise<unknown>
  onConfirmRearm: () => Promise<unknown>
  onRetryRearm: () => Promise<unknown>
  onRefresh: () => Promise<unknown>
  operationPending?: boolean
}

/**
 * Reviewed drawdown re-arm workflow (OKX Demo only): check prerequisites,
 * review the server-valued drawdown against bound limits, then confirm
 * re-arm. Re-arm never starts trading.
 */
export function DrawdownRearmView({
  model,
  onCheckRearm,
  onRetryCheck,
  onConfirmRearm,
  onRetryRearm,
  onRefresh,
  operationPending = false,
}: DrawdownRearmViewProps) {
  const [rearmDialogOpen, setRearmDialogOpen] = useState(false)
  const { summary, operation: activeOperation, checkDecision, reviewDecision, canRetryCheck, canRetryRearm,
    isChecking, isRearming, checkError, rearmError, hasAccess, rearmed, stage, blockers,
    valuation, previewValid, previewSecondsRemaining } = model

  // 1. Permission Denied Entry
  if (!hasAccess || checkDecision.reason === 'permission_required') {
    return (
      <Surface className="p-6 text-center">
        <div className="mx-auto grid h-12 w-12 place-items-center rounded-full bg-app-warning/10 text-app-warning">
          <ShieldAlert size={24} />
        </div>
        <h3 className="mt-4 font-heavy text-lg font-bold text-app-text">
          Administrator Access Required (manage_recovery required)
        </h3>
        <p className="mx-auto mt-2 max-w-md text-xs text-app-muted leading-relaxed">
          You do not have permission to review the drawdown stop. Please contact a system Administrator to inspect or re-arm the Demo drawdown breach.
        </p>
      </Surface>
    )
  }

  const isCheckDisabled = Boolean(!checkDecision.allowed || isChecking || isRearming || operationPending)
  const checkLockReason = checkDecision.reason ?? (checkDecision.allowed ? undefined : 'Check re-arm unavailable')
  const handleConfirmRearm = async () => {
    try {
      await onConfirmRearm()
      setRearmDialogOpen(false)
    } catch {
      // Keep the dialog open; the controller owns the error message.
    }
  }

  return (
    <Surface className="p-5 md:p-6">
      <div className="flex flex-col justify-between gap-3 border-b border-app-border/80 pb-4 sm:flex-row sm:items-center">
        <div>
          <div className="flex items-center gap-2">
            <ShieldCheck size={20} className="text-app-action" />
            <h3 className="font-heavy text-lg font-bold text-app-text">
              Drawdown Re-arm (OKX Demo)
            </h3>
          </div>
          <p className="mt-1 text-xs text-app-muted">
            Reviewed re-arm of a stopped Demo drawdown breach. Re-arm keeps limits, peaks, positions and history; trading stays stopped. Ordinary technical recovery is unchanged.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Badge tone={rearmed ? 'success' : stage === 'review_required' ? 'brand' : 'neutral'} className="text-xs">
            {rearmed ? 'Re-armed' : stage === 'review_required' ? 'Ready for review' : 'Observation'}
          </Badge>
          {activeOperation && (
            <Badge tone="brand" className="text-xs">
              {activeOperation.status} · {stage}
            </Badge>
          )}
        </div>
      </div>

      {/* Re-armed success banner */}
      {rearmed && (
        <div className="mt-5 rounded-card border border-app-success/30 bg-app-success/10 p-4 text-xs text-app-text">
          <div className="flex items-start gap-3">
            <CheckCircle2 size={20} className="mt-0.5 shrink-0 text-app-success" />
            <div>
              <h4 className="font-bold text-sm">Drawdown Re-armed</h4>
              <p className="mt-1 leading-relaxed">
                The reviewed breach latch is cleared and the existing limits, peaks, positions and history are retained.
                Trading remains STOPPED. Start a new session separately when market conditions are reviewed.
              </p>
            </div>
          </div>
        </div>
      )}

      {/* Blockers list */}
      {blockers.length > 0 && (
        <div className="mt-5 rounded-card border border-app-danger/30 bg-app-danger/5 p-4">
          <h4 className="flex items-center gap-1.5 text-xs font-bold uppercase tracking-wider text-app-danger">
            <AlertOctagon size={15} /> Re-arm Blockers
          </h4>
          <ul className="mt-2.5 space-y-2 text-xs text-app-text">
            {blockers.map((blocker, index) => (
              <li key={`${blocker.code}-${index}`} className="rounded-button border border-app-border/70 bg-app-surface p-2.5">
                <span className="font-mono font-bold text-app-danger">{blocker.code}</span>
                <p className="mt-1 text-app-muted">{blocker.detail}</p>
                <p className="mt-1 text-app-muted">Next action: {blocker.next_action}</p>
              </li>
            ))}
          </ul>
        </div>
      )}

      {activeOperation?.detail && (
        <p className="mt-4 text-xs text-app-muted">{activeOperation.detail}</p>
      )}

      {/* Server-valued drawdown review */}
      {valuation && (
        <div className="mt-4 space-y-1.5">
          <span className="text-[11px] font-semibold text-app-text">Server drawdown valuation:</span>
          <div className="rounded-card border border-app-border bg-app-surface-muted/40 p-3 text-xs">
            <table className="w-full text-left">
              <thead>
                <tr className="border-b border-app-border text-app-muted font-semibold">
                  <th className="p-2">Scope</th>
                  <th className="p-2">Drawdown</th>
                  <th className="p-2">Limit</th>
                  <th className="p-2">PnL</th>
                  <th className="p-2">Peak</th>
                  <th className="p-2">Mark</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-app-border/60 font-mono">
                {valuation.global && (
                  <tr>
                    <td className="p-2 font-sans font-medium text-app-text">Global</td>
                    <td className="p-2">{valuation.global.drawdown ?? '—'}</td>
                    <td className="p-2">{valuation.global.limit ?? '—'}</td>
                    <td className="p-2">{valuation.global.pnl ?? '—'}</td>
                    <td className="p-2">{valuation.global.peak ?? '—'}</td>
                    <td className="p-2 text-app-muted">—</td>
                  </tr>
                )}
                {valuation.controllers.map((row) => (
                  <tr key={row.id}>
                    <td className="p-2 font-sans font-medium text-app-text">{row.id}</td>
                    <td className="p-2">{row.metric.drawdown ?? '—'}</td>
                    <td className="p-2">{row.metric.limit ?? '—'}</td>
                    <td className="p-2">{row.metric.pnl ?? '—'}</td>
                    <td className="p-2">{row.metric.peak ?? '—'}</td>
                    <td className="p-2 text-app-muted">
                      {valuation.marks.find((mark) => mark.id === row.id)?.midPrice ?? '—'}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {valuation.withinLimits !== null && (
              <p className={`mt-2 text-[11px] font-medium ${valuation.withinLimits ? 'text-app-success' : 'text-app-danger'}`}>
                {valuation.withinLimits
                  ? 'Every applicable drawdown is below its bound limit.'
                  : 'A drawdown is still at or above a bound limit — re-arm is blocked.'}
              </p>
            )}
          </div>
        </div>
      )}

      {/* Server review expiry */}
      {activeOperation?.expires_at && stage === 'review_required' && (
        <p className="mt-3 flex items-center gap-1.5 text-xs text-app-warning">
          <Clock size={14} />
          <span>
            Review expiry: {new Date(activeOperation.expires_at).toLocaleString('en-US')} ·{' '}
            {previewValid ? `${previewSecondsRemaining}s remaining` : 'Expired — run a new check'}
          </span>
        </p>
      )}

      {(checkError || rearmError) && (
        <div role="alert" className="mt-4 rounded-card border border-app-danger/30 bg-app-danger/10 p-3 text-xs text-app-danger">
          {checkError ?? rearmError}
        </div>
      )}

      {summary && (
        <p className="mt-3 text-xs text-app-muted">
          Control version v{summary.control_version} · latest review: {activeOperation ? `${activeOperation.status} (${stage})` : 'none'}.
        </p>
      )}

      {/* Action Buttons */}
      <div className="mt-6 flex flex-wrap items-center justify-between gap-3 border-t border-app-border/70 pt-4">
        <div className="flex flex-wrap gap-2">
          <Button variant="secondary" onClick={() => { void onRefresh() }} className="h-8 px-3 text-xs">
            Refresh status
          </Button>
          {canRetryCheck && (
            <Button variant="secondary" onClick={() => { void onRetryCheck() }} disabled={isChecking || isRearming} className="h-8 px-3 text-xs">
              Retry same Check
            </Button>
          )}
          <Button
            variant="secondary"
            onClick={() => { void onCheckRearm() }}
            disabled={isCheckDisabled}
            title={checkLockReason}
            aria-describedby={checkLockReason ? 'drawdown-check-lock-reason' : undefined}
            className="h-8 px-3 text-xs gap-1.5 font-bold"
          >
            {isChecking ? (
              <>
                <Loader2 size={14} className="animate-spin" />
                <span>Checking…</span>
              </>
            ) : (
              <>
                <RefreshCw size={14} />
                <span>Check re-arm</span>
              </>
            )}
          </Button>
          {isCheckDisabled && checkLockReason && (
            <span id="drawdown-check-lock-reason" role="note" className="self-center text-xs text-app-warning font-medium">
              {checkLockReason}
            </span>
          )}
        </div>

        <div className="flex gap-2">
          {canRetryRearm && (
            <Button variant="secondary" onClick={() => { void onRetryRearm() }} disabled={isChecking || isRearming} className="h-8 px-3 text-xs">
              Retry same Re-arm
            </Button>
          )}
          {stage === 'review_required' && (
            <Button
              variant="danger"
              disabled={!reviewDecision.allowed || isChecking || isRearming || !previewValid}
              title={!previewValid ? 'Review expired — run a new check' : reviewDecision.reason ?? (reviewDecision.allowed ? undefined : 'Re-arm unavailable')}
              onClick={() => setRearmDialogOpen(true)}
              className="h-8 px-3 text-xs font-bold"
            >
              {isRearming ? (
                <>
                  <Loader2 size={14} className="animate-spin" />
                  <span>Re-arming…</span>
                </>
              ) : (
                <span>Confirm re-arm</span>
              )}
            </Button>
          )}
        </div>
      </div>

      <DrawdownRearmDialog
        open={rearmDialogOpen}
        onOpenChange={(open) => setRearmDialogOpen(open)}
        onConfirmRearm={handleConfirmRearm}
        isRearming={isRearming}
        error={rearmError}
        previewValid={previewValid}
        valuation={valuation}
      />
    </Surface>
  )
}
