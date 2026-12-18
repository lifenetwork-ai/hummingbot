import { useEffect, useState } from 'react'
import { useNavigate } from '@tanstack/react-router'
import { ArrowRight, ChevronDown } from 'lucide-react'
import { notify } from '../core/feedback/notify'
import { buildConfigurationReview } from '../features/session-control/configuration-review'
import { ConfigurationReadOnlyView } from '../features/session/ConfigurationReadOnlyView'
import { FeedbackDetailsView } from '../features/session/FeedbackDetailsView'
import type { SessionReview } from '../features/session-control/session-control'
import { defaultSessionDurationMode } from '../features/session-control/session-control'
import { useSessionControl } from '../features/session-control/useSessionControl'
import { useSessionConfiguration } from '../features/history/useHistoryQueries'
import { useCommandReceipt } from '../core/api/hooks'
import { useOperationalContext } from '../features/operational-context/useOperationalContext'
import { CurrentSessionSummary } from '../features/session/CurrentSessionSummary'
import { CommandReceiptTracker } from '../features/session/CommandReceiptTracker'
import { usePreviousSessionCommand } from '../features/session/usePreviousSessionCommand'
import { SessionConfigForm, type SessionDraftConfig } from '../features/session/SessionConfigForm'
import { SessionDiffReview } from '../features/session/SessionDiffReview'
import { Button } from '../shared/components/Button'
import { cn } from '../shared/utils/cn'
import { MotionPage } from '../shared/motion/MotionPage'

const sessionSteps = [
  { id: 'form', label: 'Configure' },
  { id: 'review', label: 'Review diff' },
  { id: 'tracker', label: 'Confirm' },
] as const

export function SessionPage() {
  const navigate = useNavigate()
  const context = useOperationalContext()
  const control = useSessionControl()
  const profilesQuery = control.profiles
  const currentSessionId = context.status.data?.session?.id
  const pinned = useSessionConfiguration(currentSessionId)
  const [step, setStep] = useState<'form' | 'review' | 'tracker'>('form')
  const [draftConfig, setDraftConfig] = useState<SessionDraftConfig | null>(null)
  const [reviewed, setReviewed] = useState<SessionReview | null>(null)
  const [validationErrors, setValidationErrors] = useState<Record<string, string>>({})
  const [submitError, setSubmitError] = useState<string | null>(null)
  const receipt = useCommandReceipt(control.commandReceipt?.reference.id)
  const previousCommand = usePreviousSessionCommand(receipt.data)
  useEffect(() => {
    if (step === 'tracker' && receipt.data?.status === 'succeeded'
      && (receipt.data.action === 'start' || receipt.data.action === 'switch')) {
      const actionLabel = receipt.data.action === 'switch'
        ? 'Switch command completed — check Overview for live quotes'
        : 'Start command completed — check Overview for live quotes'
      const profileHint = draftConfig?.selection === 'random'
        ? 'Random profile cycle requested; verify live quotes on Overview.'
        : draftConfig?.profileId
          ? `Profile ${draftConfig.profileId} requested; verify live quotes on Overview.`
          : 'Verify live quotes on Overview.'
      notify.info(actionLabel, {
        id: 'session-submit',
        description: profileHint,
      })
      void navigate({ to: '/', replace: true })
    }
  }, [step, receipt.data?.status, receipt.data?.action, draftConfig?.selection, draftConfig?.profileId, navigate])
  const currentControlVersion = context.controlVersion
  const reportError = (error: unknown) => error instanceof Error ? error.message : 'Could not verify the outcome of the operation.'
  const handleReview = (action: 'start' | 'switch', draft: SessionDraftConfig) => {
    if (draft.marketMode === null) { setValidationErrors({ marketMode: 'Select a market from the catalogue.' }); return }
    const checked = control.review(action, { ...draft, marketMode: draft.marketMode })
    setValidationErrors(checked.errors)
    if (!checked.review) return
    control.clearReviewedFeedback()
    setReviewed(checked.review)
    setDraftConfig(draft)
    setSubmitError(null)
    setStep('review')
  }
  const handleConfirmSubmit = async () => {
    if (!reviewed) return
    setSubmitError(null)
    notify.loading('Applying session configuration...', { id: 'session-submit' })
    try {
      await control.submitReviewed(reviewed)
      setStep('tracker')
      notify.info('Configuration receipt received — verification not yet complete', {
        id: 'session-submit',
        description: 'Track the receipt and watch status/actual orders to verify the outcome.',
      })
    }
    catch (error) {
      const msg = reportError(error)
      setSubmitError(msg)
      notify.dismiss('session-submit')
    }
  }
  const retry = async (stop = false) => {
    notify.info('Retrying the previous command...', { id: 'session-retry' })
    try {
      if (stop) await control.retryStop()
      else { await control.retryPending(); setStep('tracker') }
      notify.info('Retry receipt received — continuing to track', { id: 'session-retry' })
    }
    catch (error) {
      const msg = reportError(error)
      setSubmitError(msg)
      notify.dismiss('session-retry')
    }
  }
  const pinnedRequest = pinned.data?.request
  const configurationReview = buildConfigurationReview(profilesQuery.data, pinned.data)
  const refreshReview = () => { void control.refreshStatus(); void control.refreshProfiles(); if (currentSessionId) void pinned.refetch(); setStep('form') }
  const [configurationOpen, setConfigurationOpen] = useState(false)

  return (
    <MotionPage>
      <div className="mx-auto w-full max-w-[1536px] px-4 pb-16 pt-4 sm:px-6 sm:pt-6 md:px-8 lg:px-10">
        <header className="mb-5 flex flex-wrap items-center justify-between gap-x-6 gap-y-3">
          <h1 className="font-heavy text-2xl font-bold tracking-tight text-app-text md:text-3xl">Session</h1>
          <ol aria-label="Session setup progress" className="flex flex-wrap items-center gap-x-3 gap-y-2 text-xs font-semibold">
            {sessionSteps.map(({ id, label }, index) => (
              <li key={id} aria-current={step === id ? 'step' : undefined} className={cn(
                'flex items-center gap-2',
                step === id ? 'text-app-text' : 'text-app-muted',
              )}>
                {index > 0 && <ArrowRight aria-hidden="true" size={14} className="text-app-muted" />}
                <span aria-hidden="true" className={cn(
                  'grid size-6 shrink-0 place-items-center rounded-full border tabular-nums',
                  step === id ? 'border-app-action bg-app-action/15 text-app-action' : 'border-app-border text-app-muted',
                )}>{index + 1}</span>
                {label}
              </li>
            ))}
          </ol>
        </header>

        {/* Unified Operational Notices */}
        {(submitError || profilesQuery.isError || control.pendingRetry || control.stopPendingRetry || control.stopReceipt || (step === 'form' && (context.status.phase !== 'ready' || !profilesQuery.isSuccess))) && (
          <div className="mb-5 space-y-2 rounded-card border border-app-border/80 bg-app-surface-muted/30 p-3.5 text-xs">
            {submitError && <p role="alert" className="text-sm font-medium text-app-danger">{submitError}</p>}
            {profilesQuery.isError && <p role="alert" className="text-sm text-app-danger">Failed to load the catalogue. <button type="button" className="underline font-bold" onClick={() => { void control.refreshProfiles() }}>Try again</button></p>}
            {control.pendingRetry && <div className="text-sm text-app-warning flex items-center justify-between gap-2"><span>Command outcome unknown.</span> <Button variant="secondary" onClick={() => { void retry() }}>Retry with same body/key</Button></div>}
            {control.stopPendingRetry && <div className="text-sm text-app-warning flex items-center justify-between gap-2"><span>Stop outcome unknown.</span> <Button variant="secondary" onClick={() => { void retry(true) }}>Retry stop with same body/key</Button></div>}
            {control.stopReceipt && <p role="status" className="text-xs text-app-muted">Stop receipt {control.stopReceipt.reference.id}: {control.stopReceipt.status ?? 'Unknown'} · Positions remain open; check actual orders.</p>}
            {step === 'form' && (context.status.phase !== 'ready' || !profilesQuery.isSuccess) && <p role="status" className="text-sm text-app-muted">Waiting for verified status and catalogue. <button type="button" className="underline font-bold ml-1" onClick={() => { void control.refreshStatus(); void control.refreshProfiles() }}>Refresh data sources</button></p>}
          </div>
        )}

        {control.commandReceipt && step !== 'tracker' && (
          <div className="mb-5">
            <CommandReceiptTracker receipt={receipt.data} previousReceipt={previousCommand.previous} previousLoading={previousCommand.isLoading} isLoading={receipt.isLoading} error={receipt.error?.message} />
          </div>
        )}

        {step === 'form' && (
          <div className="grid items-start gap-4 lg:grid-cols-[minmax(15rem,1fr)_minmax(0,2fr)]">
            <CurrentSessionSummary
              status={context.status.data}
              configuration={pinned.isSuccess ? pinned.data : undefined}
              observationState={context.observationState}
            />
            {context.status.phase === 'ready' && profilesQuery.isSuccess && (
              <SessionConfigForm
                initialConfig={draftConfig ?? undefined}
                defaultDurationMode={defaultSessionDurationMode(profilesQuery.data)}
                initialAction={context.actions.start.allowed ? 'start' : 'switch'}
                actionAvailability={{ start: context.actions.start, switch: context.actions.switch }}
                activeSessionId={currentSessionId}
                validationErrors={validationErrors}
                feedbackModel={control.formFeedback}
                onRetry={control.pendingRetry ? () => { void retry() } : undefined}
                onRefresh={refreshReview}
                onReview={refreshReview}
                operationBlockedReason={control.commandBlocksNew ? 'Tracking an unfinished operation.' : null}
                profilesData={profilesQuery.data}
                isLoading={profilesQuery.isLoading}
                onSubmitReview={handleReview}
              />
            )}
          </div>
        )}

        {step === 'review' && draftConfig && (
          <SessionDiffReview
            configurationReview={configurationReview}
            currentConfig={pinnedRequest ? {
              marketMode: pinnedRequest.market_mode,
              selection: pinnedRequest.selection,
              profileId: pinnedRequest.profile_id,
              profileIds: pinnedRequest.profile_ids ?? pinned.data?.catalogue.random.profile_ids,
              durationMode: pinnedRequest.duration_mode,
              durationSeconds: pinnedRequest.duration_seconds,
              sessionId: pinned.data?.session_id,
            } : undefined}
            currentConfigurationAvailable={!currentSessionId || pinned.isSuccess}
            proposedProfileIds={profilesQuery.data?.catalogue.random.profile_ids}
            proposedConfig={draftConfig}
            action={reviewed?.action}
            controlVersion={reviewed?.reviewedAtVersion ?? currentControlVersion}
            isSubmitting={control.submitting}
            submitAllowed={Boolean(reviewed && context.status.phase === 'ready' && profilesQuery.isSuccess && context.controlVersion === reviewed.reviewedAtVersion && profilesQuery.data.catalogue_hash === reviewed.catalogueHash && context.actions[reviewed.action].allowed && !control.commandBlocksNew)}
            blockedDetail={reviewed && !context.actions[reviewed.action].allowed ? context.actions[reviewed.action].detail : undefined}
            onBack={() => setStep('form')}
            onConfirmSubmit={() => { void handleConfirmSubmit() }}
          />
        )}

        {step === 'tracker' && (
          <CommandReceiptTracker
            receipt={receipt.data}
            previousReceipt={previousCommand.previous}
            previousLoading={previousCommand.isLoading}
            isLoading={receipt.isLoading || control.submitting}
            error={submitError ?? receipt.error?.message}
            onReset={() => {
              setStep('form')
            }}
          />
        )}

        {step !== 'form' && <FeedbackDetailsView feedback={control.formFeedback.feedback} globalFields={control.formFeedback.globalFields} onRetry={control.pendingRetry ? () => { void retry() } : undefined} onRefresh={refreshReview} onReview={refreshReview} />}
        {control.stopFormFeedback.feedback && <FeedbackDetailsView title="Stop Feedback" feedback={control.stopFormFeedback.feedback} globalFields={control.stopFormFeedback.globalFields} onRetry={control.stopPendingRetry ? () => { void retry(true) } : undefined} onRefresh={() => { void control.refreshStatus() }} />}
        {(configurationReview.current || configurationReview.pinned) && (
          <details className="group mt-4 rounded-card border border-app-border bg-app-surface"
            onToggle={(event) => setConfigurationOpen(event.currentTarget.open)}>
            <summary className="flex min-h-12 cursor-pointer list-none items-center gap-2 rounded-card px-4 text-sm font-semibold text-app-text focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action [&::-webkit-details-marker]:hidden">
              <ChevronDown size={16} aria-hidden="true" className="-rotate-90 text-app-muted group-open:rotate-0" />
              Pinned configuration and catalogue
            </summary>
            {configurationOpen && (
              <div className="border-t border-app-border p-3 sm:p-4">
                <ConfigurationReadOnlyView model={configurationReview} />
              </div>
            )}
          </details>
        )}
      </div>
    </MotionPage>
  )
}
