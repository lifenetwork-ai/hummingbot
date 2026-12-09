import { useState } from 'react'
import { notify } from '../../core/feedback/notify'
import { FeedbackDetailsView } from '../session/FeedbackDetailsView'
import { DrawdownRearmView } from '../admin/DrawdownRearmView'
import { useDrawdownRearmOperationContext } from './RecoveryOperationContext'

/** Reviewed drawdown re-arm unit: wires toasts and feedback to the re-arm view. */
export function DrawdownRearmUnit() {
  const rearm = useDrawdownRearmOperationContext()
  const [checkError, setCheckError] = useState<string>()
  const [rearmError, setRearmError] = useState<string>()

  const runCheck = async (retry = false) => {
    setCheckError(undefined)
    const id = retry ? 'drawdown-rearm-retry' : 'drawdown-rearm'
    notify.loading(retry ? 'Retrying drawdown check...' : 'Checking drawdown re-arm prerequisites...', { id })
    try {
      await (retry ? rearm.retryCheck() : rearm.check())
      notify.info(retry ? 'Retry check receipt received — continuing to monitor' : 'Check receipt received — awaiting drawdown review', { id })
    } catch (error) {
      setCheckError(error instanceof Error ? error.message : 'Drawdown re-arm check failed.')
      notify.dismiss(id)
    }
  }

  const runRearm = async (retry = false) => {
    setRearmError(undefined)
    const id = retry ? 'drawdown-rearm-confirm-retry' : 'drawdown-rearm-confirm'
    notify.loading(retry ? 'Retrying drawdown re-arm...' : 'Applying reviewed drawdown re-arm...', { id })
    try {
      await (retry ? rearm.retryRearm() : rearm.confirmRearm())
      notify.info(retry ? 'Retry re-arm receipt received — continuing to monitor' : 'Re-arm receipt received — monitoring final verification', { id })
    } catch (error) {
      setRearmError(error instanceof Error ? error.message : 'Drawdown re-arm failed.')
      notify.dismiss(id)
      throw error
    }
  }

  const model = { ...rearm.viewModel, checkError, rearmError }
  return <>
    <DrawdownRearmView model={model}
      operationPending={rearm.operationPending}
      onCheckRearm={() => runCheck()}
      onRetryCheck={() => runCheck(true)}
      onConfirmRearm={() => runRearm()}
      onRetryRearm={() => runRearm(true)}
      onRefresh={rearm.refresh} />
    <FeedbackDetailsView title="Drawdown re-arm check feedback" feedback={rearm.feedback.check.feedback}
      globalFields={rearm.feedback.check.globalFields}
      onRetry={rearm.canRetryCheck ? () => { void runCheck(true) } : undefined}
      onRefresh={() => { void rearm.refresh() }} onReview={() => { void rearm.refresh() }} />
    <FeedbackDetailsView title="Drawdown re-arm confirm feedback" feedback={rearm.feedback.rearm.feedback}
      globalFields={rearm.feedback.rearm.globalFields}
      onRetry={rearm.canRetryRearm ? () => { void runRearm(true) } : undefined}
      onRefresh={() => { void rearm.refresh() }} onReview={() => { void rearm.refresh() }} />
  </>
}
