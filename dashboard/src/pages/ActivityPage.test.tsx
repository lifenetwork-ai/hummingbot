import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { http, HttpResponse } from 'msw'
import { setupPageApi, pageApiUrl, pageWrapper } from '../test/operationalTest'
import { completionStatus } from '../test/mocks/completionFixtures'
import { useOperationalContext } from '../features/operational-context/useOperationalContext'
import { contextStatus } from '../test/mocks/contextFixtures'
import { pageProfiles } from '../test/operationalTest'
import { commandReceipt, reconciliationReceipt } from '../test/mocks/receiptFixtures'
import { server } from '../test/mocks/server'
import { ActivityPage } from './ActivityPage'

const navigate = vi.fn()
let searchTab: string | undefined
let searchSessionId: string | undefined
vi.mock('@tanstack/react-router', () => ({
  useSearch: () => ({ tab: searchTab, session_id: searchSessionId }),
  useNavigate: () => navigate,
  Link: ({ search, children, 'aria-label': ariaLabel }: {
    search: { session_id?: string }; children: React.ReactNode; 'aria-label'?: string
  }) => (
    <a href={`/activity?tab=events${search.session_id ? `&session_id=${search.session_id}` : ''}`} aria-label={ariaLabel}>{children}</a>
  ),
}))

setupPageApi()
describe('ActivityPage integrated controller', () => {
  it('pauses reconciliation latest reads outside its active tab and retries the same request after switching away', async () => {
    const latestReads: number[] = []
    const requests: { body: unknown; key: string | null }[] = []
    server.use(
      http.get(`${pageApiUrl}/reconciliation`, () => { latestReads.push(Date.now()); return HttpResponse.json({ check: null, report: { state: 'not_checked' } }) }),
      http.get(`${pageApiUrl}/reconciliation/:id`, ({ params }) => HttpResponse.json({ id: params.id, status: 'accepted', report: { state: 'checking', markets: [] } })),
      http.post(`${pageApiUrl}/reconciliation/check`, async ({ request }) => {
        requests.push({ body: await request.json(), key: request.headers.get('Idempotency-Key') })
        return requests.length === 1 ? HttpResponse.error() : HttpResponse.json({ id: 'retry-check', status: 'accepted' }, { status: 202 })
      }),
    )
    render(<ActivityPage />, { wrapper: pageWrapper() })
    const submit = await screen.findByRole('button', { name: 'Request Reconciliation' })
    await waitFor(() => expect(submit).toBeEnabled())
    fireEvent.click(submit)
    await screen.findByRole('button', { name: 'Retry check with same body/key' })
    fireEvent.click(screen.getByRole('button', { name: /Session Events/ }))
    const readsWhileInactive = latestReads.length
    await new Promise((resolve) => setTimeout(resolve, 30))
    expect(latestReads).toHaveLength(readsWhileInactive)
    fireEvent.click(screen.getByRole('button', { name: /Exchange Reconciliation/ }))
    fireEvent.click(await screen.findByRole('button', { name: 'Retry check with same body/key' }))
    await waitFor(() => expect(requests).toHaveLength(2))
    expect(requests[1]).toEqual(requests[0])
  })
  it('derives the active tab from URL search and syncs clicks to it', async () => {
    searchTab = 'events'
    try {
      render(<ActivityPage />, { wrapper: pageWrapper() })
      fireEvent.click(screen.getByRole('button', { name: /Commands/ }))
      expect(navigate).toHaveBeenCalledWith({ to: '/activity', search: { tab: 'commands' } })
      navigate.mockClear()
      fireEvent.click(screen.getByRole('button', { name: /Session Events/ }))
      expect(navigate).toHaveBeenCalledWith({ to: '/activity', search: { tab: 'events' } })
    } finally {
      searchTab = undefined
    }
  })
  it.each([
    { stale: true, session_matches: true },
    { stale: false, session_matches: false },
  ])('uses the recorded session for events (stale=$stale, matches=$session_matches)', async (observation) => {
    const reads: string[] = []
    server.use(
      http.get(`${pageApiUrl}/status`, () => HttpResponse.json({
        ...contextStatus, session: { id: 'successor' }, observed_session: { id: 'previous' },
        observation: { ...contextStatus.observation, ...observation },
      })),
      http.get(`${pageApiUrl}/sessions/:id/events`, ({ params }) => {
        reads.push(String(params.id))
        return HttpResponse.json({ items: [], next_cursor: null })
      }),
      http.get(`${pageApiUrl}/sessions/:id/configuration`, ({ params }) => HttpResponse.json({
        session_id: params.id, profile_id: 'follow_market', catalogue: pageProfiles.catalogue,
        started_by_recovery: true, recovery_previous_session_id: 'previous',
      })),
    )
    searchTab = 'events'
    try {
      render(<ActivityPage />, { wrapper: pageWrapper() })
      await screen.findByRole('link', { name: 'View previous session previous' })
      await waitFor(() => expect(reads).toEqual(['successor']))
    } finally {
      searchTab = undefined
    }
  })
  it('updates the pinned session link and timeline when recovery starts its successor', async () => {
    let current = 'original'
    const reads: string[] = []
    server.use(
      http.get(`${pageApiUrl}/status`, () => HttpResponse.json({
        ...contextStatus, session: { id: current }, control_version: current === 'original' ? 7 : 8,
      })),
      http.get(`${pageApiUrl}/sessions/:id/events`, ({ params }) => {
        reads.push(String(params.id))
        const items = current === 'original' ? [] : [{ id: 1, event_type: 'recovery_session_linked' }]
        return HttpResponse.json({ items, next_cursor: null })
      }),
      http.get(`${pageApiUrl}/sessions/:id/configuration`, ({ params }) => HttpResponse.json({
        session_id: params.id, profile_id: 'follow_market', catalogue: pageProfiles.catalogue,
        stopped_by_recovery: true, recovery_next_session_id: current === 'original' ? null : current,
      })),
    )
    function RefreshStatus() {
      const { refreshStatus, status } = useOperationalContext()
      return <button onClick={() => void refreshStatus()}>Refresh {status.data?.session?.id}</button>
    }
    searchTab = 'events'
    searchSessionId = 'original'
    try {
      render(<><ActivityPage /><RefreshStatus /></>, { wrapper: pageWrapper() })
      await screen.findByText('Stop requested by')
      const refresh = await screen.findByRole('button', { name: 'Refresh original' })
      await waitFor(() => expect(reads).toEqual(['original']))
      current = 'successor'
      fireEvent.click(refresh)
      expect(await screen.findByRole('link', { name: 'View next session successor' })).toBeVisible()
      await waitFor(() => expect(reads).toEqual(['original', 'original']))
    } finally {
      searchTab = undefined
      searchSessionId = undefined
    }
  })
  it('reads a linked previous session without changing the current session', async () => {
    const eventSessionIds: string[] = []
    server.use(
      http.get(`${pageApiUrl}/status`, () => HttpResponse.json({ ...contextStatus, observed_session: { id: 'current-session' } })),
      http.get(`${pageApiUrl}/sessions/:id/events`, ({ params }) => {
        eventSessionIds.push(String(params.id))
        return HttpResponse.json({ items: [], next_cursor: null })
      }),
      http.get(`${pageApiUrl}/sessions/:id/configuration`, ({ params }) => HttpResponse.json({
        session_id: params.id, profile_id: 'follow_market', catalogue: pageProfiles.catalogue,
        stopped_by_recovery: true, recovery_next_session_id: 'current-session',
      })),
    )
    searchTab = 'events'
    searchSessionId = 'previous-session'
    try {
      render(<ActivityPage />, { wrapper: pageWrapper() })
      expect(await screen.findByText('Stop requested by')).toBeInTheDocument()
      expect(screen.getByText('Automatic recovery')).toBeInTheDocument()
      expect(screen.getByRole('link', { name: 'View next session current-session' })).toHaveAttribute('href', '/activity?tab=events&session_id=current-session')
      expect(await screen.findByRole('link', { name: 'View current session' })).toHaveAttribute('href', '/activity?tab=events')
      expect(screen.getByText('Viewing session')).toBeInTheDocument()
      expect(eventSessionIds).toContain('previous-session')
      expect(eventSessionIds).not.toContain('current-session')
    } finally {
      searchTab = undefined
      searchSessionId = undefined
    }
  })

  it('follows a specific check and retains mismatch after receipt success', async () => {
    let writes = 0
    server.use(http.post(`${pageApiUrl}/reconciliation/check`, () => { writes++; return HttpResponse.json({ ...reconciliationReceipt, id: 'check-specific', status: 'accepted' }, { status: 202 }) }),
      http.get(`${pageApiUrl}/reconciliation/:id`, ({ params }) => HttpResponse.json({ ...reconciliationReceipt, id: params.id, status: 'succeeded', report: { ...reconciliationReceipt.report, state: 'mismatch' } })))
    render(<ActivityPage />, { wrapper: pageWrapper() })
    const button = await screen.findByRole('button', { name: 'Request Reconciliation' })
    await waitFor(() => expect(button).toBeEnabled())
    fireEvent.click(button)
    await within(screen.getByRole('region', { name: 'Current check' })).findByText('Discrepancy Detected')
    expect(writes).toBe(1)
    fireEvent.click(screen.getByRole('button', { name: /Session Events/ }))
    expect(await screen.findByRole('heading', { name: /Pinned Configuration/ })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /Commands/ }))
    expect(await screen.findByRole('heading', { name: /Command History/ })).toBeInTheDocument()
  })
  it('keeps the current-state and completed-check details separate', async () => {
    server.use(http.get(`${pageApiUrl}/reconciliation`, () => HttpResponse.json({ check: reconciliationReceipt, report: reconciliationReceipt.report })))
    render(<ActivityPage />, { wrapper: pageWrapper() })
    expect(screen.getByRole('heading', { name: 'Activity', level: 1 })).toBeInTheDocument()
    expect(await screen.findByRole('heading', { name: 'Current check' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Latest completed check' })).toBeInTheDocument()
    const inspected = await screen.findByRole('table', { name: 'Markets inspected in the latest completed check' })
    expect(within(inspected).getByRole('rowheader', { name: 'Spot' })).toBeInTheDocument()
    expect(within(inspected).getByText('exchange_order_missing_locally')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'View session events' }))
    expect(navigate).toHaveBeenCalledWith({ to: '/activity', search: { tab: 'events' } })
  })

  it('keeps a Viewer observational and does not expose an enabled check', async () => {
    render(<ActivityPage />, { wrapper: pageWrapper({ read: true }) })
    expect(await screen.findByRole('button', { name: 'Request Reconciliation' })).toBeDisabled()
  })
  it('binds command filters, selected historical configuration, receipt inspection and audit lookup without replay', async () => {
    const reads: URL[] = []
    let writes = 0
    server.use(
      // The events tab defaults to the current session.
      http.get(`${pageApiUrl}/status`, () => HttpResponse.json({ ...contextStatus, observed_session: { id: 'past-session' } })),
      http.get(`${pageApiUrl}/commands`, ({ request }) => { reads.push(new URL(request.url)); return HttpResponse.json({ items: [{ ...commandReceipt, id: 'historical-command', status: 'failed', session_id: 'past-session' }], next_cursor: null }) }),
      http.get(`${pageApiUrl}/commands/:id`, ({ params }) => HttpResponse.json({ ...commandReceipt, id: params.id, status: 'failed', session_id: 'past-session' })),
      http.get(`${pageApiUrl}/audit`, ({ request }) => { reads.push(new URL(request.url)); return HttpResponse.json({ items: [], next_cursor: null }) }),
      http.get(`${pageApiUrl}/sessions`, () => HttpResponse.json({ items: [{ id: 'past-session', profile_id: 'follow_market', status: 'stopped', request: completionStatus.session?.request, config_hash: 'historical-config', configuration_url: '/sessions/past-session/configuration', events_url: '/sessions/past-session/events', created_at: '', last_event_at: '', is_current: false, state_source: 'last_recorded_transition' }], next_cursor: null })),
      http.get(`${pageApiUrl}/sessions/:id/configuration`, ({ params }) => HttpResponse.json({ session_id: params.id, profile_id: 'follow_market', config_hash: 'historical-config', catalogue_hash: 'historical-catalogue', profile_context: 'at_creation', source: 'session_created_event', legacy_overrides: [], request: completionStatus.session?.request, catalogue: pageProfiles.catalogue })),
      http.post(`${pageApiUrl}/*`, () => { writes++; return HttpResponse.json({}, { status: 500 }) }),
    )
    render(<ActivityPage />, { wrapper: pageWrapper() })
    fireEvent.click(screen.getByRole('button', { name: /Commands/ }))
    const status = await screen.findByLabelText('Status')
    fireEvent.change(status, { target: { value: 'failed' } })
    await waitFor(() => expect(reads.some((url) => url.pathname.endsWith('/commands') && url.searchParams.get('status') === 'failed' && url.searchParams.get('limit') === '10')).toBe(true))
    fireEvent.click(await screen.findByRole('button', { name: 'Inspect' }))
    const dialog = await screen.findByRole('dialog', { name: /Receipt Inspection/ })
    expect(await within(dialog).findByText('failed')).toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole('button', { name: /Audit/ }))
    await waitFor(() => expect(reads.some((url) => url.pathname.endsWith('/audit') && url.searchParams.get('operation_id') === 'historical-command')).toBe(true))
    expect(screen.getByRole('button', { name: 'Audit / Actor Lookup' })).toHaveFocus()
    fireEvent.click(screen.getByRole('button', { name: /Session Events/ }))
    expect(await screen.findByTitle('historical-config')).toBeInTheDocument()
    expect(screen.getByText(/Profile context: at_creation/)).toBeInTheDocument()
    expect(writes).toBe(0)
  })

})
