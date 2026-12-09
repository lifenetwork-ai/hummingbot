import { AlertTriangle, Loader2, ShieldCheck } from 'lucide-react'
import { useEffect, useState } from 'react'
import { Badge } from '../../shared/components/Badge'
import { Button } from '../../shared/components/Button'
import { Dialog } from '../../shared/components/Dialog'
import type { DrawdownValuation } from '../recovery/rearm-presentation'

export interface DrawdownRearmDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  onConfirmRearm: () => Promise<unknown> | void
  isRearming?: boolean
  error?: string | null
  previewValid?: boolean
  valuation: DrawdownValuation | null
}

/**
 * Explicit reviewed confirmation for POST /risk/drawdown/rearm. Re-arm retains
 * limits, peaks, positions and history, and always leaves trading stopped.
 */
export function DrawdownRearmDialog({
  open,
  onOpenChange,
  onConfirmRearm,
  isRearming = false,
  error = null,
  previewValid = true,
  valuation,
}: DrawdownRearmDialogProps) {
  const [acknowledged, setAcknowledged] = useState(false)

  useEffect(() => {
    setAcknowledged(false)
  }, [open])

  const handleClose = () => {
    if (!isRearming) {
      setAcknowledged(false)
      onOpenChange(false)
    }
  }

  const handleSubmit = async () => {
    if (!acknowledged) return
    if (!previewValid) return
    await onConfirmRearm()
    setAcknowledged(false)
  }

  const isConfirmDisabled = isRearming || !acknowledged || !previewValid
  const lockReason = isRearming
    ? 'Re-arm is currently in progress.'
    : !previewValid
      ? 'The drawdown review has expired. Run a new check before re-arming.'
      : !acknowledged
        ? 'Explicit confirmation required: acknowledge that limits, peaks and history are retained and trading stays stopped.'
        : undefined

  const withinLimits = valuation?.withinLimits ?? null

  return (
    <Dialog
      open={open}
      onClose={handleClose}
      title="Confirm Drawdown Re-arm"
      description="Re-arm the existing drawdown limits after the reviewed check. The bot stays stopped; Start remains a separate operation."
      className="max-w-lg"
    >
      <div className="space-y-4 text-xs text-app-text">
        <div className="rounded-card border border-app-warning/30 bg-app-warning/10 p-3.5 space-y-2">
          <div className="flex items-start gap-2.5">
            <ShieldCheck size={18} className="text-app-warning mt-0.5 shrink-0" />
            <div>
              <h4 className="font-bold text-app-text">Re-arm keeps risk history</h4>
              <p className="mt-1 leading-relaxed text-app-muted">
                Re-arm clears only the reviewed drawdown breach latch. Risk limits, PnL peaks, positions, order and fill
                history remain bound to the existing checkpoint. The system will leave the bot in a
                <strong> Safe Stopped (Stopped)</strong> state — it will NOT automatically resume trading.
              </p>
            </div>
          </div>
        </div>

        {valuation && (
          <div className="rounded-card border border-app-border bg-app-surface-muted/40 p-3 space-y-2">
            <div className="flex items-center justify-between">
              <span className="font-semibold text-app-text">Reviewed valuation</span>
              {withinLimits !== null && (
                <Badge tone={withinLimits ? 'success' : 'danger'} className="text-[10px]">
                  {withinLimits ? 'Within limits' : 'Limit reached'}
                </Badge>
              )}
            </div>
            <dl className="grid gap-1 font-mono text-[11px] text-app-muted">
              {valuation.global && (
                <div>
                  global drawdown: <span className="text-app-text">{valuation.global.drawdown ?? '—'}</span>
                  {valuation.global.limit !== null && <> / <span className="text-app-text">{valuation.global.limit}</span></>}
                </div>
              )}
              {valuation.controllers.map((row) => (
                <div key={row.id}>
                  {row.id}: <span className="text-app-text">{row.metric.drawdown ?? '—'}</span>
                  {row.metric.limit !== null && <> / <span className="text-app-text">{row.metric.limit}</span></>}
                </div>
              ))}
            </dl>
            <p className="text-[10px] text-app-muted">
              The service re-checks drawdown from fresh OKX books before finalizing; a limit that is reached again leaves HALT in place.
            </p>
          </div>
        )}

        <label className="flex items-start gap-2.5 cursor-pointer rounded-button border border-app-border/80 bg-app-surface p-3 hover:bg-app-surface-muted/30">
          <input
            type="checkbox"
            id="confirm-drawdown-rearm"
            checked={acknowledged}
            onChange={(e) => setAcknowledged(e.target.checked)}
            disabled={isRearming}
            className="mt-0.5 h-4 w-4 rounded border-app-border text-app-action focus:ring-app-action"
          />
          <span className="text-xs text-app-text font-medium leading-relaxed">
            I have reviewed the current drawdown against the bound limits and confirm re-arming the existing limits.
            Trading remains stopped after this operation.
          </span>
        </label>

        {!previewValid && (
          <div className="rounded-card border border-app-danger/30 bg-app-danger/10 p-3 text-app-danger flex items-start gap-2">
            <AlertTriangle size={15} className="mt-0.5 shrink-0" />
            <div>
              <strong>Review expired:</strong> Run a new drawdown check before re-arming.
            </div>
          </div>
        )}

        {error && (
          <div className="rounded-card border border-app-danger/30 bg-app-danger/10 p-3 text-app-danger flex items-start gap-2">
            <AlertTriangle size={15} className="mt-0.5 shrink-0" />
            <div>
              <strong>Error applying re-arm:</strong> {error}
            </div>
          </div>
        )}

        <div className="flex justify-end gap-2 pt-1">
          <Button variant="secondary" onClick={handleClose} disabled={isRearming} className="h-8 px-3 text-xs">
            Cancel
          </Button>
          <Button
            variant="danger"
            onClick={() => { void handleSubmit() }}
            disabled={isConfirmDisabled}
            title={lockReason}
            aria-describedby={lockReason ? 'drawdown-rearm-lock-reason' : undefined}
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
        </div>
        {lockReason && (
          <p id="drawdown-rearm-lock-reason" role="note" className="text-[11px] text-app-warning font-medium">
            {lockReason}
          </p>
        )}
      </div>
    </Dialog>
  )
}
