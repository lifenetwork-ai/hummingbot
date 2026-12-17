import { SessionRecoveryDetails } from './SessionRecoveryDetails'
import type { components } from '../../core/api/schema'
import { Badge } from '../../shared/components/Badge'
import { CopyableId } from '../../shared/components/CopyableId'
import { Surface } from '../../shared/components/Surface'
import { formatDuration } from '../../shared/utils/formatters'
import type { ObservationState } from '../operational-context/context'

type RuntimeStatus = components['schemas']['StatusResponseOutput']

const marketNames = {
  spot: 'Spot',
  perpetual: 'Perpetual',
  both: 'Spot and Perpetual',
}

export function CurrentSessionSummary({
  status,
  configuration,
  observationState,
}: {
  status?: RuntimeStatus
  configuration?: components['schemas']['SessionConfigurationResponseOutput']
  observationState: ObservationState
}) {
  const observed = observationState === 'fresh' ? status?.observed_session : null
  const session = observed ?? status?.session
  const verifiedHalt = observationState === 'fresh' && (status?.phase === 'halted' || status?.recovery?.halted)
  const running = observed?.status === 'running' && status?.running === true && status.phase === 'running'
  const label = verifiedHalt ? 'Halted' : running ? 'Running' : observed?.status === 'running' ? 'Activity unverified'
    : observed?.status ?? (observationState === 'fresh' && !session && status?.running === false ? 'No active session' : 'Unverified')
  const request = session?.request
  const recoverySession = configuration?.session_id === session?.id ? configuration : undefined

  return (
    <Surface className="min-w-0 p-5 md:p-6">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-app-border pb-3">
        <h2 className="font-heavy text-lg font-bold text-app-text">Current session</h2>
        <Badge tone={verifiedHalt ? 'danger' : running ? 'success' : 'neutral'} className="capitalize">{label}</Badge>
      </div>
      {request ? (
        <>
          {!observed && <p className="mt-3 text-xs text-app-muted">Recorded configuration. Runtime observation is unavailable.</p>}
          <dl className="mt-4 grid grid-cols-[auto_minmax(0,1fr)] gap-x-5 gap-y-3 text-sm">
            <dt className="text-app-muted">Market</dt>
            <dd className="font-medium text-app-text">{marketNames[request.market_mode]}</dd>
            <dt className="text-app-muted">Profile</dt>
            <dd className="break-words font-mono text-app-text">{observed?.profile_id ?? request.profile_id ?? '—'}</dd>
            <dt className="text-app-muted">Profile mode</dt>
            <dd className="font-medium text-app-text">{request.selection === 'random' ? 'Random selection' : 'Fixed profile'}</dd>
            <dt className="text-app-muted">Duration</dt>
            <dd className="font-medium tabular-nums text-app-text">
              {request.duration_mode === 'until_stopped' ? 'Until manually stopped' : formatDuration(request.duration_seconds)}
            </dd>
            <dt className="text-app-muted">Session ID</dt>
            <dd className="min-w-0"><CopyableId id={session.id} truncateLength={10} copyLabel="Copy active session ID" /></dd>
            {recoverySession && <SessionRecoveryDetails session={recoverySession} />}
          </dl>
        </>
      ) : (
        <p className="mt-4 text-sm text-app-muted">
          {label === 'No active session' ? 'Configure a proposed session to get started.' : 'No session configuration is available.'}
        </p>
      )}
    </Surface>
  )
}
