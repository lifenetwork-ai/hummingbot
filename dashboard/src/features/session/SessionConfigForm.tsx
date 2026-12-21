import { useEffect, useMemo, useState, type ReactNode } from 'react'
import { motion, useReducedMotion } from 'framer-motion'
import { ArrowRight, Check } from 'lucide-react'
import type { components } from '../../core/api/schema'
import type { FormFeedbackModel } from '../../core/api/operation-feedback'
import { Badge } from '../../shared/components/Badge'
import { Button } from '../../shared/components/Button'
import { Input } from '../../shared/components/Input'
import { Select } from '../../shared/components/Select'
import { Surface } from '../../shared/components/Surface'
import { cn } from '../../shared/utils/cn'
import { FeedbackDetailsView } from './FeedbackDetailsView'

function SegmentedTrack({ children, label }: { children: ReactNode; label: string }) {
  return (
    <fieldset className="min-w-0">
      <legend className="mb-2 text-xs font-semibold text-app-text">{label}</legend>
      <div className="flex items-center gap-1 rounded-lg border border-app-border/70 bg-app-surface-muted/40 p-1">
        {children}
      </div>
    </fieldset>
  )
}

/**
 * Selectable choice option for segmented option groups (action, market,
 * profile, duration). Uses neutral elevation and a crisp indicator rather
 * than a heavy solid accent fill, preventing visual competition with the primary CTA.
 */
function ChoiceCard({
  active,
  disabled,
  onClick,
  children,
}: {
  active: boolean
  disabled?: boolean
  onClick: () => void
  children: ReactNode
}) {
  const reduceMotion = useReducedMotion()
  return (
    <button
      type="button"
      aria-pressed={active}
      disabled={disabled}
      onClick={onClick}
      className={cn(
        'group relative flex min-h-10 min-w-0 flex-1 items-center justify-center rounded-md px-1.5 py-2 sm:px-3 text-xs font-medium transition-all duration-150',
        'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action',
        active
          ? 'border border-app-border/80 bg-app-surface text-app-text font-semibold shadow-xs dark:bg-app-surface-muted'
          : 'border border-transparent text-app-muted hover:bg-app-surface/60 hover:text-app-text',
        disabled && 'cursor-not-allowed opacity-40 hover:bg-transparent hover:text-app-muted',
      )}
    >
      <span className="flex items-center justify-center gap-1.5 text-center">
        {active && (
          <motion.span
            aria-hidden="true"
            className="flex items-center justify-center text-app-action shrink-0"
            initial={reduceMotion ? false : { scale: 0.6, opacity: 0 }}
            animate={{ scale: 1, opacity: 1 }}
            transition={{ type: 'spring', duration: 0.25, bounce: 0 }}
          >
            <Check size={13} strokeWidth={2.5} />
          </motion.span>
        )}
        <span>{children}</span>
      </span>
    </button>
  )
}

export interface SessionDraftConfig {
  marketMode: 'spot' | 'perpetual' | 'both' | null
  selection: 'fixed' | 'random'
  profileId: string | null
  durationMode: 'timed' | 'until_stopped'
  durationSeconds: number | null
}

export interface SessionConfigFormProps {
  initialConfig?: Partial<SessionDraftConfig>
  /** Catalogue default from `defaultSessionDurationMode` (logic); used only to initialize an untouched selection. */
  defaultDurationMode?: SessionDraftConfig['durationMode'] | null
  initialAction: 'start' | 'switch'
  actionAvailability: Record<'start' | 'switch', { allowed: boolean; detail: string }>
  stopAvailability?: { allowed: boolean; detail: string }
  onRequestStop?: () => void
  activeSessionId?: string | null
  validationErrors?: Record<string, string>
  operationBlockedReason?: string | null
  profilesData?: components['schemas']['ProfilesResponseOutput'] | null
  isLoading?: boolean
  isSubmitting?: boolean
  onSubmitReview: (action: 'start' | 'switch', draft: SessionDraftConfig) => void
  feedbackModel?: FormFeedbackModel | null
  onRetry?: () => void
  onRefresh?: () => void
  onReview?: () => void
}

export function SessionConfigForm({
  initialConfig,
  defaultDurationMode,
  initialAction,
  actionAvailability,
  stopAvailability,
  onRequestStop,
  activeSessionId,
  validationErrors = {},
  operationBlockedReason,
  profilesData,
  isLoading,
  isSubmitting,
  onSubmitReview,
  feedbackModel,
  onRetry,
  onRefresh,
  onReview,
}: SessionConfigFormProps) {
  const [action, setAction] = useState<'start' | 'switch'>(initialAction)
  const [marketMode, setMarketMode] = useState<'spot' | 'perpetual' | 'both' | null>(initialConfig?.marketMode ?? null)
  const [selection, setSelection] = useState<'fixed' | 'random'>(initialConfig?.selection ?? 'fixed')
  const [profileId, setProfileId] = useState<string | null>(initialConfig?.profileId ?? null)
  const [durationMode, setDurationMode] = useState<'timed' | 'until_stopped' | null>(initialConfig?.durationMode ?? null)
  const [durationSeconds, setDurationSeconds] = useState<number | null>(initialConfig?.durationSeconds ?? null)

  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({})

  // Profiles list from catalogue
  const catalogue = profilesData?.catalogue
  const profileEntries = useMemo(() => (catalogue?.profiles ? Object.keys(catalogue.profiles) : []), [catalogue?.profiles])
  const marketModes = useMemo(() => profilesData?.market_modes ?? [], [profilesData?.market_modes])
  const randomProfiles = catalogue?.random?.profile_ids ?? []
  const minSeconds = catalogue?.min_duration_seconds ?? 0
  const maxSeconds = catalogue?.max_duration_seconds ?? 0
  const defaultSeconds = catalogue?.default_duration_seconds ?? 0
  const durationModes = useMemo(() => (profilesData?.duration_modes ?? ['timed']).filter((mode) => mode !== 'until_stopped' || catalogue?.allow_until_stopped), [profilesData?.duration_modes, catalogue?.allow_until_stopped])

  useEffect(() => {
    if (marketMode === null && marketModes.length > 0) setMarketMode(marketModes[0]!)
    // Initialize an untouched duration selection from the catalogue default; never overwrite an explicit operator choice.
    if (profilesData && durationMode === null && durationModes.length > 0) {
      setDurationMode(defaultDurationMode && durationModes.includes(defaultDurationMode) ? defaultDurationMode : durationModes[0]!)
    }
    if (selection === 'fixed' && profileId === null && profileEntries.length > 0) setProfileId(profileEntries[0]!)
  }, [marketMode, marketModes, durationMode, durationModes, defaultDurationMode, profilesData, selection, profileId, profileEntries])

  const handleValidateAndSubmit = (e: React.FormEvent) => {
    e.preventDefault()
    const errors: Record<string, string> = {}

    if (marketMode === null || !marketModes.includes(marketMode)) errors.marketMode = 'Market is not in the current catalogue.'
    if (selection === 'fixed' && (!profileId || !profileEntries.includes(profileId))) errors.profileId = 'Please select a profile present in the catalogue.'
    if (selection === 'random' && randomProfiles.length === 0) errors.selection = 'Catalogue currently has no profiles available for random selection.'
    if (!actionAvailability[action].allowed) errors.action = actionAvailability[action].detail
    if (action === 'switch' && !activeSessionId) errors.action = 'No active session running to switch.'
    if (durationMode === null || !durationModes.includes(durationMode)) errors.durationMode = 'Duration is not in the current catalogue.'
    if (durationMode === 'timed') {
      const requestedSeconds = durationSeconds ?? defaultSeconds
      if (!Number.isSafeInteger(requestedSeconds) || (minSeconds > 0 && requestedSeconds < minSeconds) || (maxSeconds > 0 && requestedSeconds > maxSeconds)) {
        errors.durationSeconds = 'Duration must be within catalogue limits.'
      }
    }

    if (Object.keys(errors).length > 0) {
      setFieldErrors(errors)
      return
    }

    setFieldErrors({})
    if (operationBlockedReason) return
    onSubmitReview(action, {
      marketMode,
      selection,
      profileId: selection === 'fixed' ? profileId : null,
      durationMode: durationMode!,
      durationSeconds: durationMode === 'timed' ? durationSeconds : null,
    })
  }

  return (
    <Surface className="min-w-0 p-5 md:p-6">
      <h2 className="border-b border-app-border pb-3 font-heavy text-lg font-bold text-app-text">
        Proposed session
      </h2>

      <form onSubmit={handleValidateAndSubmit} className="mt-5 space-y-5">
        <div>
          <SegmentedTrack label="Session action">
            {(['start', 'switch'] as const).map((intent) => (
              <ChoiceCard
                key={intent}
                active={action === intent}
                disabled={!actionAvailability[intent].allowed}
                onClick={() => { setAction(intent); setFieldErrors((current) => ({ ...current, action: '' })) }}
              >
                {intent === 'start' ? 'Start new session' : 'Switch session'}
              </ChoiceCard>
            ))}
          </SegmentedTrack>
          {(!actionAvailability.start.allowed || !actionAvailability.switch.allowed) && (
            <div className="mt-2 flex flex-wrap items-center justify-between gap-2">
              <p className="text-xs text-app-muted">
                {!actionAvailability.start.allowed && actionAvailability.start.detail}
                {!actionAvailability.start.allowed && !actionAvailability.switch.allowed ? ' · ' : ''}
                {!actionAvailability.switch.allowed && actionAvailability.switch.detail}
              </p>
              {activeSessionId && onRequestStop && (
                <Button
                  type="button"
                  size="sm"
                  variant="danger"
                  disabled={stopAvailability ? !stopAvailability.allowed : false}
                  title={
                    stopAvailability && !stopAvailability.allowed
                      ? stopAvailability.detail
                      : 'Stops active quoting and cancels MM orders while keeping existing positions open.'
                  }
                  onClick={onRequestStop}
                >
                  Stop session
                </Button>
              )}
            </div>
          )}
          {(fieldErrors.action || validationErrors.action || operationBlockedReason || feedbackModel?.inlineErrors.action?.length) && (
            <p className="mt-1 text-xs text-app-danger">{operationBlockedReason || validationErrors.action || fieldErrors.action || feedbackModel?.inlineErrors.action?.join(', ')}</p>
          )}
        </div>
        {/* 1. Market Mode */}
        <div>
          <SegmentedTrack label="Market">
            {marketModes.map((id) => (
              <ChoiceCard key={id} active={marketMode === id} onClick={() => setMarketMode(id)}>
                {id === 'both' ? 'Both (Spot & Perp)' : id === 'spot' ? 'Spot' : 'Perpetual (Perp)'}
              </ChoiceCard>
            ))}
          </SegmentedTrack>
          {(fieldErrors.marketMode || validationErrors.marketMode || feedbackModel?.inlineErrors.marketMode?.length) && (
            <p className="mt-1 text-xs text-app-danger">{validationErrors.marketMode || fieldErrors.marketMode || feedbackModel?.inlineErrors.marketMode?.join(', ')}</p>
          )}
        </div>

        {/* 2. Profile Selection */}
        <div>
          <SegmentedTrack label="Profile mode">
            <ChoiceCard active={selection === 'fixed'} onClick={() => setSelection('fixed')}>
              Fixed Profile
            </ChoiceCard>
            <ChoiceCard active={selection === 'random'} disabled={randomProfiles.length === 0} onClick={() => setSelection('random')}>
              Random Selection
            </ChoiceCard>
          </SegmentedTrack>
          {selection === 'fixed' ? (
            <div className="mt-2.5 rounded-lg border border-app-border/60 bg-app-surface-muted/20 p-3">
              <Select
                id="profile-select"
                label="Profile in catalogue"
                sizeVariant="md"
                value={profileId ?? ''}
                onChange={(e) => setProfileId(e.target.value || null)}
                error={validationErrors.profileId || fieldErrors.profileId || feedbackModel?.inlineErrors.profileId?.[0]}
                options={[
                  { value: '', label: 'Select profile' },
                  ...profileEntries.map((profile) => ({ value: profile, label: profile })),
                ]}
              />
            </div>
          ) : (
            <p className="mt-2 text-xs text-app-muted">Catalogue random pool: {randomProfiles.join(', ') || 'No profiles available'}</p>
          )}
          {(fieldErrors.selection || validationErrors.selection || feedbackModel?.inlineErrors.selection?.length) && (
            <p className="mt-1 text-xs text-app-danger">{validationErrors.selection || fieldErrors.selection || feedbackModel?.inlineErrors.selection?.join(', ')}</p>
          )}
        </div>

        {/* 3. Duration Mode */}
        <div>
          <SegmentedTrack label="Duration">
            {durationModes.map((mode) => (
              <ChoiceCard
                key={mode}
                active={durationMode === mode}
                disabled={mode === 'until_stopped' && !catalogue?.allow_until_stopped}
                onClick={() => setDurationMode(mode)}
              >
                {mode === 'timed' ? 'Timed' : 'Until manually stopped'}
              </ChoiceCard>
            ))}
          </SegmentedTrack>
          {(fieldErrors.durationMode || validationErrors.durationMode || feedbackModel?.inlineErrors.durationMode?.length) && (
            <p className="mt-1 text-xs text-app-danger">{validationErrors.durationMode || fieldErrors.durationMode || feedbackModel?.inlineErrors.durationMode?.join(', ')}</p>
          )}
        </div>

        {/* 4. Timed Input */}
        {durationMode === 'timed' && (
          <div>
            <div className="rounded-card border border-app-border p-3">
              <label className="flex cursor-pointer items-center gap-2 text-xs font-semibold text-app-text">
                <input type="checkbox" checked={durationSeconds === null}
                  className="size-4 cursor-pointer accent-app-action"
                  onChange={(event) => setDurationSeconds(event.target.checked ? null : defaultSeconds)} />
                Use default duration from YAML ({defaultSeconds} seconds)
              </label>
              {durationSeconds !== null && <Input id="duration-input" label="Duration (seconds)" type="number" min={minSeconds} max={maxSeconds} step={1}
                value={durationSeconds} onChange={(event) => setDurationSeconds(event.target.value === '' ? 0 : Number(event.target.value))}
                error={validationErrors.durationSeconds || validationErrors.duration_seconds || fieldErrors.durationSeconds || feedbackModel?.inlineErrors.durationSeconds?.[0]} />}
            </div>
          </div>
        )}

        {/* Read-Only Managed Settings Note */}
        <div className="rounded-card border border-app-border/60 bg-app-surface-muted/20 px-3.5 py-2.5 text-xs text-app-muted flex items-center justify-between gap-2">
          <span>Position budgets, spread skew, and drawdown limits are synchronized automatically from the catalogue YAML.</span>
          <Badge size="sm" tone="neutral" className="shrink-0">Managed YAML</Badge>
        </div>

        {/* Feedback Details and Diagnostics (T-15) */}
        {(feedbackModel?.feedback || (feedbackModel?.globalFields && feedbackModel.globalFields.length > 0)) && (
          <FeedbackDetailsView
            feedback={feedbackModel.feedback}
            globalFields={feedbackModel.globalFields}
            onRetry={onRetry}
            onRefresh={onRefresh}
            onReview={onReview}
          />
        )}

        {/* Submit review */}
        <div className="border-t border-app-border pt-4 sm:text-right">
          {(Object.keys(validationErrors).length > 0 || operationBlockedReason) && !fieldErrors.action && (
            <p role="alert" className="mb-2 text-xs text-app-danger">{operationBlockedReason || Object.values(validationErrors).join(' ')}</p>
          )}
          <Button
            type="submit"
            disabled={isLoading || isSubmitting || !actionAvailability[action].allowed || Boolean(operationBlockedReason)}
            className="w-full justify-center sm:w-auto"
          >
            <span>Continue: Review Configuration Diff</span>
            <ArrowRight size={16} />
          </Button>
        </div>
      </form>
    </Surface>
  )
}
