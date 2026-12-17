import { Link } from '@tanstack/react-router'
import type { components } from '../../core/api/schema'

type RecoverySession = Pick<
  components['schemas']['SessionConfigurationResponseOutput'],
  'started_by_recovery' | 'stopped_by_recovery' | 'recovery_previous_session_id' | 'recovery_next_session_id'
>

export function SessionRecoveryDetails({ session }: { session: RecoverySession }) {
  const previous = session.started_by_recovery ? session.recovery_previous_session_id : null
  const next = session.stopped_by_recovery ? session.recovery_next_session_id : null
  return (
    <>
      {session.started_by_recovery && (
        <>
          <dt className="text-app-muted">Start requested by</dt>
          <dd className="text-app-text">Automatic recovery</dd>
        </>
      )}
      {previous && <RelatedSession label="Previous session" id={previous} />}
      {session.stopped_by_recovery && (
        <>
          <dt className="text-app-muted">Stop requested by</dt>
          <dd className="text-app-text">Automatic recovery</dd>
        </>
      )}
      {next && <RelatedSession label="Next session" id={next} />}
    </>
  )
}

function RelatedSession({ label, id }: { label: string; id: string }) {
  return (
    <>
      <dt className="text-app-muted">{label}</dt>
      <dd className="min-w-0">
        <Link to="/activity" search={{ tab: 'events', session_id: id }} aria-label={`View ${label.toLowerCase()} ${id}`}
          className="break-all font-mono text-app-action underline">
          {id}
        </Link>
      </dd>
    </>
  )
}
