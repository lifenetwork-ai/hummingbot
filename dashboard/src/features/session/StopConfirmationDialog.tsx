import { Loader2, OctagonAlert } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import type { OperationalContextModel } from '../operational-context/context'
import { Banner } from '../../shared/components/Banner'
import { Button } from '../../shared/components/Button'
import { CopyableId } from '../../shared/components/CopyableId'
import { Dialog } from '../../shared/components/Dialog'

export interface StopConfirmationDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  context?: OperationalContextModel | null
  onConfirm?: () => Promise<void> | void
  isSubmitting?: boolean
  error?: string | null
}

export function StopConfirmationDialog({
  open,
  onOpenChange,
  context,
  onConfirm,
  isSubmitting = false,
  error = null,
}: StopConfirmationDialogProps) {
  const cancelButtonRef = useRef<HTMLButtonElement>(null)
  const [successNoticed, setSuccessNoticed] = useState(false)
  const [localError, setLocalError] = useState<string | null>(null)

  const stopAvailability = context?.actions.stop
  const isAllowed = stopAvailability?.allowed === true && Boolean(onConfirm)
  const blockedReason = stopAvailability?.detail || stopAvailability?.reasonCode || 'Stop action is currently not permitted'

  const sessionId = context?.status.data?.observed_session?.id || context?.status.data?.session?.id || '—'
  const controlVersion = context?.controlVersion ?? '—'
  const rawMarketMode = context?.status.data?.observed_session?.request?.market_mode
    ?? context?.status.data?.session?.request?.market_mode
  const applicableMarketsLabel = rawMarketMode === 'spot'
    ? 'Spot only (active session)'
    : rawMarketMode === 'perpetual'
      ? 'Perpetual only (active session)'
      : 'All (Spot & Perpetual)'

  useEffect(() => {
    if (open) {
      setSuccessNoticed(false)
      setLocalError(null)
      setTimeout(() => {
        cancelButtonRef.current?.focus()
      }, 50)
    }
  }, [open])

  const handleConfirm = async () => {
    if (!isAllowed || isSubmitting) return
    try {
      if (onConfirm) {
        await onConfirm()
      }
      setSuccessNoticed(true)
      setTimeout(() => {
        onOpenChange(false)
      }, 1500)
    } catch (failure) {
      const msg = failure instanceof Error ? failure.message : 'Stop submission outcome unknown; track receipt before retrying.'
      setLocalError(msg)

    }
  }

  return (
    <Dialog
      open={open}
      onClose={() => {
        if (!isSubmitting) {
          onOpenChange(false)
        }
      }}
      title="Stop market making; positions remain open"
      description="Confirm stopping active market-making quoting operations."
      className="max-w-lg"
    >
      <div className="space-y-4 text-sm text-app-text">
        {/* Core Guarantee Alert */}
        <div className="rounded-card border border-app-danger/30 bg-app-danger/10 p-4">
          <div className="flex items-start gap-3">
            <OctagonAlert className="mt-0.5 shrink-0 text-app-danger" size={20} />
            <div className="space-y-2">
              <h4 className="font-heavy text-sm font-bold text-app-danger">
                Stop MM; positions remain open
              </h4>
              <div className="space-y-1.5 text-xs leading-5 text-app-text">
                <p className="font-semibold">What this action WILL do:</p>
                <ul className="list-disc space-y-1 pl-4">
                  <li>Stops placing new market-making quotes and <strong>cancels active MM orders</strong>. Track receipt and exchange observations to verify cancellation.</li>
                </ul>
                <p className="pt-1 font-semibold">What this action will NOT do:</p>
                <ul className="list-disc space-y-1 pl-4">
                  <li><strong>Perpetual positions REMAIN OPEN</strong> — they are not force-closed to the market.</li>
                  <li><strong>Spot holdings are NOT sold</strong>; balances stay in your exchange wallet.</li>
                </ul>
                <p className="pt-1 font-semibold">When to use vs DO NOT use:</p>
                <ul className="list-disc space-y-1 pl-4">
                  <li><strong>Use</strong> when you want to pause all bot quoting cleanly or before maintenance/incident escalation.</li>
                  <li><strong>Do NOT use</strong> just because Spot Outflow paused BUY orders or because a retained Perpetual position is marked <strong>STALE</strong> — check Capital Protection and Exchange Reconciliation first.</li>
                </ul>
              </div>
            </div>
          </div>
        </div>

        {/* Session context details */}
        <div className="rounded-card border border-app-border/80 bg-app-surface-muted/50 p-3.5 text-xs space-y-2">
          <div className="flex justify-between items-center gap-2">
            <span className="text-app-muted shrink-0">Target session ID:</span>
            {sessionId !== '—' ? (
              <CopyableId id={sessionId} copyLabel="Copy session ID" />
            ) : (
              <span className="font-mono font-semibold text-app-text">—</span>
            )}
          </div>
          <div className="flex justify-between items-center">
            <span className="text-app-muted">Control version:</span>
            <span className="font-mono text-app-text">v{controlVersion}</span>
          </div>
          <div className="flex justify-between items-center">
            <span className="text-app-muted">Applicable markets:</span>
            <span className="font-medium text-app-text">{applicableMarketsLabel}</span>
          </div>
        </div>

        {/* Blocked reason banner if not allowed */}
        {!isAllowed && (
          <Banner variant="warning" size="sm">
            <strong>Action currently blocked:</strong> {blockedReason}
          </Banner>
        )}

        {/* Error message */}
        {(error || localError) && (
          <Banner variant="error" size="sm">
            <strong>Command submission error:</strong> {error || localError}
          </Banner>
        )}

        {/* Success confirmation note */}
        {successNoticed && (
          <Banner variant="success" size="sm">
            Stop receipt received; completion not yet verified. Track progress in the operational context bar.
          </Banner>
        )}

        {/* Modal Actions */}
        <div className="mt-6 flex flex-col-reverse justify-end gap-2.5 sm:flex-row pt-2 border-t border-app-border/70">
          <Button
            ref={cancelButtonRef}
            variant="secondary"
            onClick={() => onOpenChange(false)}
            disabled={isSubmitting}
            className="w-full sm:w-auto"
          >
            Cancel (Keep running)
          </Button>

          <Button
            variant="danger"
            onClick={handleConfirm}
            disabled={!isAllowed || isSubmitting || successNoticed}
            className="w-full sm:w-auto font-bold"
          >
            {isSubmitting ? (
              <span className="flex items-center gap-1.5">
                <Loader2 size={14} className="animate-spin" />
                <span>Processing stop...</span>
              </span>
            ) : (
              <span>Confirm stop bot now</span>
            )}
          </Button>
        </div>
      </div>
    </Dialog>
  )
}
