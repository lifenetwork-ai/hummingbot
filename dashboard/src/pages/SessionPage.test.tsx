import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { http, HttpResponse } from 'msw'
import { setupPageApi, pageApiUrl, pageProfiles, pageWrapper } from '../test/operationalTest'
import type { components } from '../core/api/schema'
import { contextStatus } from '../test/mocks/contextFixtures'
import { completionStatus } from '../test/mocks/completionFixtures'
import { useOperationalContext } from '../features/operational-context/useOperationalContext'
import { commandReceipt } from '../test/mocks/receiptFixtures'
import { notify } from '../core/feedback/notify'
import { server } from '../test/mocks/server'
import { SessionPage } from './SessionPage'
const navigate = vi.hoisted(() => vi.fn())
vi.mock('@tanstack/react-router', () => ({
  useNavigate: () => navigate,
  Link: ({ children, to, search, 'aria-label': ariaLabel }: {
    children: React.ReactNode; to: string; search?: { tab: string; session_id: string }; 'aria-label'?: string
  }) => (
    <a href={search ? `${to}?tab=${search.tab}&session_id=${search.session_id}` : to} aria-label={ariaLabel}>{children}</a>
  ),
}))
setupPageApi()
beforeEach(() => navigate.mockClear())
function stopped() {
  server.use(http.get(`${pageApiUrl}/status`, () => HttpResponse.json({ ...contextStatus, control_version: 5, desired_state: 'stopped', session: null,
    actions: { start: { allowed: true, detail: 'Ready', reason_code: null }, switch: { allowed: false, detail: 'No session', reason_code: 'no_session' }, stop: { allowed: false, detail: 'No session', reason_code: 'no_session' } } })),
    http.get(`${pageApiUrl}/commands/:id`, ({ params }) => HttpResponse.json({ ...commandReceipt, id: params.id, action: 'start', status: 'succeeded' })))
}
async function review() {
  const button = await screen.findByRole('button', { name: /Continue: Review Configuration Diff/ })
  await waitFor(() => expect(button).toBeEnabled())
  fireEvent.click(screen.getByRole('button', { name: /Until manually stopped/ }))
  fireEvent.click(button)
  await screen.findByRole('heading', { name: /Configuration Diff Review/ })
  fireEvent.click(screen.getByRole('button', { name: /Confirm & Apply New Configuration/ }))
}
describe('SessionPage integrated controller', () => {
  it('refreshes the same session after a supervisor Stop without polling its configuration', async () => {
    let recovered = false
    let configReads = 0
    const session = completionStatus.session!
    server.use(
      http.get(`${pageApiUrl}/status`, () => HttpResponse.json(recovered ? {
        ...completionStatus, control_version: completionStatus.control_version + 1, desired_state: 'stopped',
        running: false, session: { ...session, status: 'stopped' },
      } : completionStatus)),
      http.get(`${pageApiUrl}/sessions/:id/configuration`, () => {
        configReads++
        return HttpResponse.json({
          session_id: session.id, request: session.request, catalogue: pageProfiles.catalogue,
          config_hash: session.config_hash, catalogue_hash: pageProfiles.catalogue_hash, profile_id: session.profile_id,
          started_by_recovery: true, stopped_by_recovery: recovered,
        })
      }),
    )
    function RefreshStatus() {
      const { refreshStatus } = useOperationalContext()
      return <button onClick={() => void refreshStatus()}>Refresh status</button>
    }
    render(<><SessionPage /><RefreshStatus /></>, { wrapper: pageWrapper() })
    await screen.findByText('Start requested by')
    expect(screen.queryByText('Stop requested by')).not.toBeInTheDocument()
    recovered = true
    fireEvent.click(screen.getByRole('button', { name: 'Refresh status' }))
    expect(await screen.findByText('Stop requested by')).toBeVisible()
    expect(configReads).toBe(2)
  })
  it('shows the observed session beside the proposal and reviews Switch without submitting it', async () => {
    const session: components['schemas']['SessionStateOutput'] = {
      id: 'running-session', generation: 1, config_hash: 'pinned-hash', status: 'running', profile_id: 'follow_token',
      anchors: {}, started_at: null, expires_at: null, step_expires_at: null, step_index: 0,
      request: { market_mode: 'spot', selection: 'random', duration_mode: 'until_stopped', duration_seconds: null,
        profile_id: null, profile_ids: ['follow_token'], references: null, step_duration_seconds: 120 },
    }
    const submit = vi.fn(() => HttpResponse.json(commandReceipt, { status: 202 }))
    server.use(
      http.get(`${pageApiUrl}/status`, () => HttpResponse.json({ ...contextStatus, session, observed_session: session })),
      http.get(`${pageApiUrl}/sessions/:id/configuration`, () => HttpResponse.json({
        started_by_recovery: true, stopped_by_recovery: false, recovery_previous_session_id: 'stopped-session', recovery_next_session_id: null,
        session_id: session.id, catalogue: pageProfiles.catalogue, config_hash: session.config_hash,
        catalogue_hash: pageProfiles.catalogue_hash, profile_context: 'at_creation', profile_id: session.profile_id, request: session.request,
      })),
      http.post(`${pageApiUrl}/commands`, submit),
    )

    render(<SessionPage />, { wrapper: pageWrapper() })

    expect(await screen.findByRole('heading', { name: 'Proposed session' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Current session' })).toBeInTheDocument()
    expect(screen.getByText('Running')).toBeInTheDocument()
    expect(await screen.findByText('Automatic recovery')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'View previous session stopped-session' })).toHaveAttribute('href', '/activity?tab=events&session_id=stopped-session')
    expect(screen.getByText('follow_token')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Start new session' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Switch session' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByText('Configure')).toHaveAttribute('aria-current', 'step')

    const settings = screen.getByText('Pinned configuration and catalogue')
    expect(settings.closest('details')).not.toHaveAttribute('open')
    fireEvent.click(settings)
    expect(settings.closest('details')).toHaveAttribute('open')
    expect(await screen.findByRole('heading', { name: 'Pinned Session Configuration' })).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: /Continue: Review Configuration Diff/ }))
    expect(await screen.findByRole('heading', { name: 'Configuration Diff Review' })).toBeInTheDocument()
    expect(screen.getByText('Review diff')).toHaveAttribute('aria-current', 'step')
    expect(submit).not.toHaveBeenCalled()
  })

  it('reviews Start against the catalogue and polls the exact receipt without replay', async () => {
    stopped()
    const success = vi.spyOn(notify, 'success')
    const info = vi.spyOn(notify, 'info')
    const calls: unknown[] = []
    server.use(http.post(`${pageApiUrl}/commands`, async ({ request }) => { calls.push(await request.json()); return HttpResponse.json({ ...commandReceipt, id: 'started-1', action: 'start', status: 'accepted' }, { status: 202 }) }))
    render(<SessionPage />, { wrapper: pageWrapper() })
    await review()
    await waitFor(() => expect(navigate).toHaveBeenCalledWith({ to: '/', replace: true }))
    expect(success).not.toHaveBeenCalled()
    expect(info).toHaveBeenCalledWith('Configuration receipt received — verification not yet complete', expect.objectContaining({ id: 'session-submit' }))
    success.mockRestore(); info.mockRestore()
    expect(calls).toEqual([{ action: 'start', expected_version: 5, expected_catalogue_hash: 'catalogue-reviewed', market_mode: 'spot', selection: 'fixed', profile_id: 'follow_market', duration_mode: 'until_stopped', duration_seconds: null }])
    expect(screen.getAllByText('started-1').length).toBeGreaterThan(0)
  })
  it.each(['accepted', 'running', 'failed', 'superseded'])(
    'keeps the receipt tracker open for a %s command', async (status) => {
      stopped()
      server.use(
        http.post(`${pageApiUrl}/commands`, () => HttpResponse.json({ ...commandReceipt, id: 'pending-1', action: 'start', status: 'accepted' }, { status: 202 })),
        http.get(`${pageApiUrl}/commands/:id`, ({ params }) => HttpResponse.json({ ...commandReceipt, id: params.id, action: 'start', status })),
      )
      render(<SessionPage />, { wrapper: pageWrapper() })
      await review()
      await waitFor(() => expect(screen.getAllByText('pending-1').length).toBeGreaterThan(0))
      expect(navigate).not.toHaveBeenCalled()
    },
  )
  it('restores timeout state after remount and explicitly retries the identical request', async () => {
    stopped()
    const calls: { body: unknown; key: string | null }[] = []
    server.use(http.post(`${pageApiUrl}/commands`, async ({ request }) => {
      calls.push({ body: await request.json(), key: request.headers.get('Idempotency-Key') })
      return calls.length === 1 ? HttpResponse.error() : HttpResponse.json({ ...commandReceipt, id: 'retried-1', action: 'start', status: 'accepted' }, { status: 202 })
    }))
    const first = render(<SessionPage />, { wrapper: pageWrapper() })
    await review()
    await screen.findByRole('button', { name: 'Retry with same body/key' })
    first.unmount()
    render(<SessionPage />, { wrapper: pageWrapper() })
    const retry = await screen.findByRole('button', { name: 'Retry with same body/key' })
    expect(calls).toHaveLength(1)
    fireEvent.click(retry)
    await waitFor(() => expect(calls).toHaveLength(2))
    expect(calls[1]).toEqual(calls[0])
  })
  it('does not infer write permission from the route or role', async () => {
    stopped()
    render(<SessionPage />, { wrapper: pageWrapper({ read: true }) })
    const reviewButton = await screen.findByRole('button', { name: /Continue: Review Configuration Diff/ })
    expect(reviewButton).toBeDisabled()
  })
  it('binds backend field validation and request ID to the editable form while preserving the draft for a new review', async () => {
    stopped()
    const calls: { body: unknown; key: string | null }[] = []
    server.use(http.post(`${pageApiUrl}/commands`, async ({ request }) => {
      calls.push({ body: await request.json(), key: request.headers.get('Idempotency-Key') })
      return calls.length === 1 ? HttpResponse.json({ detail: 'Duration rejected', request_id: 'request-inline-1', retry: 'fix_request', fields: [{ path: 'duration_seconds', code: 'duration_out_of_bounds' }] }, { status: 422 })
        : HttpResponse.json({ ...commandReceipt, id: 'command-corrected', action: 'start', status: 'accepted' }, { status: 202 })
    }))
    render(<SessionPage />, { wrapper: pageWrapper() })
    const reviewButton = await screen.findByRole('button', { name: /Continue: Review Configuration Diff/ })
    await waitFor(() => expect(reviewButton).toBeEnabled())
    // The catalogue default is Until stopped; the operator explicitly switches to Timed
    fireEvent.click(screen.getByRole('button', { name: 'Timed' }))
    fireEvent.click(screen.getByRole('checkbox', { name: /Use default duration from YAML/ }))
    fireEvent.change(screen.getByLabelText('Duration (seconds)'), { target: { value: '999' } })
    fireEvent.click(reviewButton)
    fireEvent.click(await screen.findByRole('button', { name: /Confirm & Apply New Configuration/ }))
    await screen.findByText('Duration rejected')
    fireEvent.click(screen.getByRole('button', { name: /Back to form/ }))
    expect(await screen.findByText('duration_out_of_bounds')).toBeInTheDocument()
    expect(screen.getByLabelText('Duration (seconds)')).toHaveValue(999)
    fireEvent.click(screen.getByRole('button', { name: 'Show diagnostics details' }))
    expect(await screen.findByTitle('request-inline-1')).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('Duration (seconds)'), { target: { value: '600' } })
    fireEvent.click(screen.getByRole('button', { name: /Continue: Review Configuration Diff/ }))
    expect(calls).toHaveLength(1)
    fireEvent.click(await screen.findByRole('button', { name: /Confirm & Apply New Configuration/ }))
    await waitFor(() => expect(calls).toHaveLength(2))
    expect(calls[1].key).not.toBe(calls[0].key)
    expect(calls[1].body).toMatchObject({ duration_mode: 'timed', duration_seconds: 600 })
  })

  it('prevents a command retry POST during the backend wait window and keeps the same key afterwards', async () => {
    stopped()
    const calls: string[] = []
    server.use(http.post(`${pageApiUrl}/commands`, ({ request }) => {
      calls.push(request.headers.get('Idempotency-Key') ?? '')
      return calls.length === 1 ? HttpResponse.json({ detail: 'Wait before retrying', retry: 'wait', retry_after_seconds: 60 }, { status: 503 }) : HttpResponse.json({ ...commandReceipt, id: 'command-after-wait', action: 'start', status: 'accepted' }, { status: 202 })
    }))
    render(<SessionPage />, { wrapper: pageWrapper() })
    await review()
    const retry = await screen.findByRole('button', { name: 'Retry with same body/key' })
    fireEvent.click(retry)
    await screen.findByText('operation_cooldown')
    expect(calls).toHaveLength(1)
    const clock = vi.spyOn(Date, 'now').mockReturnValue(Date.now() + 65000)
    try {
      fireEvent.click(retry)
      await waitFor(() => expect(calls).toHaveLength(2))
      expect(calls[1]).toBe(calls[0])
    } finally { clock.mockRestore() }
  })

})
