import { useState, useEffect } from 'react'
import { Outlet } from '@tanstack/react-router'
import { Power } from 'lucide-react'
import { getAppConfig } from '../core/config/env'
import { notify } from '../core/feedback/notify'
import { AssetRibbon } from '../features/operational-context/AssetRibbon'
import { ContextBar } from '../features/operational-context/ContextBar'
import { useOperationalContext } from '../features/operational-context/useOperationalContext'
import { useTrackedReceipts } from '../core/api/useTrackedReceipts'
import { useReceiptInspection } from '../core/api/hooks'
import { useSessionControl } from '../features/session-control/useSessionControl'
import type { ReceiptReference } from '../core/api/receipt-tracking'
import { StopConfirmationDialog } from '../features/session/StopConfirmationDialog'
import { Banner } from '../shared/components/Banner'

/** Persistent operational content shared by every authenticated child route. */
export function OperationalShell() {
  const context = useOperationalContext()
  const trackedReceipts = useTrackedReceipts()
  const [selectedReceipt, setSelectedReceipt] = useState<ReceiptReference | null>(null)
  const receiptInspection = useReceiptInspection(selectedReceipt)
  const [stopDialogOpen, setStopDialogOpen] = useState(false)
  const stopControl = useSessionControl({ includeProfiles: false, trackCommands: false })
  const [stopError, setStopError] = useState<string | null>(null)
  const [dismissedStopReceiptId, setDismissedStopReceiptId] = useState<string | null>(null)

  useEffect(() => {
    if (selectedReceipt && !trackedReceipts.some((r) => r.kind === selectedReceipt.kind && r.id === selectedReceipt.id)) {
      setSelectedReceipt(null)
    }
  }, [trackedReceipts, selectedReceipt])

  const handleStopConfirm = async () => {
    setStopError(null)
    notify.loading('Submitting stop command...', { id: 'shell-stop' })
    try {
      await stopControl.stop()
      notify.info('Stop receipt received — completion not yet verified', {
        id: 'shell-stop',
        description: 'Positions remain open; track receipt and exchange observations to verify order cancellation.',
      })
    }
    catch (error) {
      const msg = error instanceof Error ? error.message : 'Stop outcome unknown.'
      setStopError(msg)
      notify.error('Stop command incomplete', {
        id: 'shell-stop',
        description: msg,
      })
      throw error
    }
  }

  return (
    <>
      <AssetRibbon />
      {/* The supervisor runs in the API process even while the trading owner is stopped. */}
      {context.status.data?.order_recovery_supervisor && (
        <div className="mx-auto w-full max-w-[1536px] px-4 pt-3 sm:px-6 md:px-8 lg:px-10">
          <Banner
            variant="warning"
            title={context.status.phase === 'ready'
              ? 'Automatic order recovery in progress.'
              : `Automatic order recovery was last reported at ${new Date(context.statusUpdatedAt).toLocaleString()}. Current status is unknown.`}
            description="Trading may restart automatically. Wait before starting a session or running manual recovery."
          />
        </div>
      )}
      {stopControl.stopPendingRetry && (
        <div className="mx-auto w-full max-w-[1536px] px-4 pt-3 sm:px-6 md:px-8 lg:px-10">
          <Banner
            variant="warning"
            title="Stop session pending retry"
            description={
              <span>
                Stop outcome unknown. {stopError && <span className="font-mono text-app-danger">{stopError}</span>}
              </span>
            }
            action={
              <button
                type="button"
                disabled={stopControl.stopping}
                onClick={() => {
                  void stopControl.retryStop().catch((error: unknown) =>
                    setStopError(error instanceof Error ? error.message : 'Retry Stop failed.')
                  )
                }}
                className="rounded-button bg-app-warning/20 px-3 py-1.5 text-xs font-semibold text-app-warning transition-colors hover:bg-app-warning/30 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-warning disabled:opacity-50"
              >
                Retry Stop with same body/key
              </button>
            }
          />
        </div>
      )}
      {stopControl.stopReceipt && dismissedStopReceiptId !== stopControl.stopReceipt.reference.id && (
        <div className="mx-auto w-full max-w-[1536px] px-4 pt-3 sm:px-6 md:px-8 lg:px-10">
          <Banner
            variant={
              stopControl.stopReceipt.status === 'succeeded'
                ? 'success'
                : stopControl.stopReceipt.status === 'failed'
                  ? 'error'
                  : 'info'
            }
            title={
              stopControl.stopReceipt.status === 'succeeded'
                ? 'Stop session completed'
                : 'Stop session status'
            }
            description={
              <span>
                Stop {stopControl.stopReceipt.reference.id}: {stopControl.stopReceipt.status ?? 'Unknown'} · Positions intact.
              </span>
            }
            onDismiss={() => setDismissedStopReceiptId(stopControl.stopReceipt?.reference.id ?? null)}
          />
        </div>
      )}
      <Outlet />

      {/* Single global stop — floating above the ContextBar, visible from any page.
          Label the control on desktop and keep it compact on mobile.
          Luôn bấm được (CTA availability, UX_MOTION): lock reason và trạng thái submitting
          hiển thị bên trong StopConfirmationDialog, không giấu sau nút disabled. */}
      <button
        type="button"
        onClick={() => setStopDialogOpen(true)}
        aria-label="Stop session"
        aria-haspopup="dialog"
        title="Opens confirmation dialog — stops market-making quotes and cancels open MM orders. Keeps Perpetual positions open and Spot holdings untouched."
        className="fixed bottom-14 right-4 z-40 inline-flex h-12 w-12 items-center justify-center gap-2 rounded-full bg-app-danger text-white shadow-lg transition-colors hover:bg-app-danger/90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-danger focus-visible:ring-offset-2 sm:right-6 sm:h-11 sm:w-auto sm:rounded-button sm:px-4"
      >
        <Power size={20} strokeWidth={2.5} className="shrink-0" aria-hidden="true" />
        <span className="hidden text-sm font-semibold sm:inline">Stop session</span>
      </button>

      {/* Operational Context persistent footer bar */}
      <ContextBar
        context={context}
        apiBaseUrl={getAppConfig().adminApiBaseUrl}
        trackedReceipts={trackedReceipts}
        selectedReceipt={selectedReceipt}
        receiptInspection={receiptInspection}
        onSelectReceipt={setSelectedReceipt}
      />

      {/* Global emergency Stop dialog accessible from anywhere in workspace */}
      <StopConfirmationDialog
        open={stopDialogOpen}
        onOpenChange={setStopDialogOpen}
        context={context}
        onConfirm={handleStopConfirm}
        isSubmitting={stopControl.stopping}
        error={stopError}
      />
    </>
  )
}
