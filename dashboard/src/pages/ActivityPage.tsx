import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate, useSearch } from '@tanstack/react-router'
import { Clock, GitCompare, Terminal } from 'lucide-react'
import { HistoryUnit } from '../features/history/HistoryUnit'
import { AuditUnit } from '../features/audit/AuditUnit'
import { useAuditState } from '../features/audit/useAuditState'
import { ReconciliationUnit } from '../features/reconciliation/ReconciliationUnit'
import { useOperationalContext } from '../features/operational-context/useOperationalContext'
import { CopyableId } from '../shared/components/CopyableId'
import { MotionPage } from '../shared/motion/MotionPage'

export type ActivityTab = 'reconciliation' | 'events' | 'commands' | 'audit'

export function ActivityPage() {
  const { status, identity, observationState } = useOperationalContext()
  const search = useSearch({ strict: false })
  const navigate = useNavigate()
  const initialTab: ActivityTab = search.tab === 'events' || search.tab === 'commands' || search.tab === 'audit' ? search.tab : 'reconciliation'
  const [activeTab, setActiveTab] = useState<ActivityTab>(initialTab)
  useEffect(() => { setActiveTab(initialTab) }, [initialTab])
  const selectTab = (tab: ActivityTab) => {
    setActiveTab(tab)
    void navigate({ to: '/activity', search: { tab } })
  }

  const currentSessionId = status.data?.session?.id ?? (observationState === 'fresh' ? status.data?.observed_session?.id : undefined)

  const viewedSessionId = activeTab === 'events' ? search.session_id || currentSessionId : currentSessionId

  const auditTabRef = useRef<HTMLButtonElement>(null)
  const focusAudit = useRef(false)
  useEffect(() => { if (activeTab === 'audit' && focusAudit.current) { auditTabRef.current?.focus(); focusAudit.current = false } }, [activeTab])
  const auditState = useAuditState()
  const historyMode = activeTab === 'events' || activeTab === 'commands' ? activeTab : 'none'
  const auditForOperation = (id: string) => { focusAudit.current = true; auditState.requestLookup(id); selectTab('audit') }

  return (
    <MotionPage>
      <div className="mx-auto w-full max-w-[1536px] px-4 pb-16 pt-4 sm:px-6 sm:pt-6 md:px-8 lg:px-10">
        {/* Header */}
        <div className="mb-6 flex flex-wrap items-center justify-between gap-3">
          <h1 className="font-heavy text-2xl font-bold tracking-tight text-app-text md:text-3xl">Activity</h1>
          {currentSessionId && (
            <div className="flex items-center gap-1.5 text-xs text-app-muted rounded-card border border-app-border bg-app-surface px-3 py-1.5">
              <span>Current session:</span>
              <CopyableId id={currentSessionId} truncateLength={10} copyLabel="Copy session ID" />
            </div>
          )}
        </div>

        {/* Tab Navigation */}
        <div className="mb-6 border-b border-app-border">
          <nav className="flex gap-2 overflow-x-auto" aria-label="Activity logs tabs">
            <button
              type="button"
              onClick={() => selectTab('reconciliation')}
              aria-current={activeTab === 'reconciliation' ? 'page' : undefined}
              className={`inline-flex min-h-11 shrink-0 items-center gap-2 whitespace-nowrap border-b-2 px-4 py-2.5 text-sm font-semibold transition-colors ${
                activeTab === 'reconciliation'
                  ? 'border-app-action text-app-action'
                  : 'border-transparent text-app-muted hover:border-app-border hover:text-app-text'
              }`}
            >
              <GitCompare size={14} />
              <span>Exchange Reconciliation</span>
            </button>

            <button
              type="button"
              onClick={() => selectTab('events')}
              aria-current={activeTab === 'events' ? 'page' : undefined}
              className={`inline-flex min-h-11 shrink-0 items-center gap-2 whitespace-nowrap border-b-2 px-4 py-2.5 text-sm font-semibold transition-colors ${
                activeTab === 'events'
                  ? 'border-app-action text-app-action'
                  : 'border-transparent text-app-muted hover:border-app-border hover:text-app-text'
              }`}
            >
              <Clock size={14} />
              <span>Session Events</span>
            </button>

            <button
              type="button"
              onClick={() => selectTab('commands')}
              aria-current={activeTab === 'commands' ? 'page' : undefined}
              className={`inline-flex min-h-11 shrink-0 items-center gap-2 whitespace-nowrap border-b-2 px-4 py-2.5 text-sm font-semibold transition-colors ${
                activeTab === 'commands'
                  ? 'border-app-action text-app-action'
                  : 'border-transparent text-app-muted hover:border-app-border hover:text-app-text'
              }`}
            >
              <Terminal size={14} />
              <span>Commands</span>
            </button>
            {identity?.permissions.read === true && <button type="button" ref={auditTabRef} aria-current={activeTab === 'audit' ? 'page' : undefined} onClick={() => selectTab('audit')} className={`inline-flex min-h-11 shrink-0 items-center gap-2 whitespace-nowrap border-b-2 px-4 py-2.5 text-sm font-semibold ${activeTab === 'audit' ? 'border-app-action text-app-action' : 'border-transparent text-app-muted'}`}>Audit / Actor Lookup</button>}
          </nav>
        </div>

        {historyMode === 'events' && viewedSessionId && viewedSessionId !== currentSessionId && (
          <div className="mb-4 flex flex-wrap items-center gap-x-3 gap-y-2 text-xs text-app-muted">
            <span>Viewing session</span>
            <CopyableId id={viewedSessionId} copyLabel="Copy viewed session ID" />
            {currentSessionId && (
              <Link to="/activity" search={{ tab: 'events' }} className="text-app-action underline">
                View current session
              </Link>
            )}
          </div>
        )}
        <HistoryUnit active={historyMode} sessionId={viewedSessionId} onAuditForOperation={auditForOperation} />
        {/* Tab content */}
        <ReconciliationUnit active={activeTab === 'reconciliation'} onViewSessionEvents={() => selectTab('events')} />

        <AuditUnit active={activeTab === 'audit'} state={auditState} />

      </div>
    </MotionPage>
  )
}
