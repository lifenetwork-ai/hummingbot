import { transferableAbortController } from 'node:util'
import { act, renderHook, waitFor } from '@testing-library/react'
import type { PropsWithChildren } from 'react'
import { http, HttpResponse } from 'msw'
import { afterAll, describe, expect, it, vi } from 'vitest'
import { ApiProvider } from '../../core/api/ApiProvider'
import { OperationalContext, type OperationalContextValue } from '../operational-context/useOperationalContext'
import { rememberAcceptedReceipt } from '../../core/api/receipt-tracking'
import { server } from '../../test/mocks/server'
import { useDrawdownRearmOperationContext, useRecoveryOperationContext } from './RecoveryOperationContext'
import { RecoveryOperationProvider } from './RecoveryOperationProvider'

const authState = vi.hoisted(() => ({ canRecover: true }))
vi.mock('../../core/auth/auth-context', () => ({ useAuth: () => ({ identity: { permissions: { manage_recovery: authState.canRecover } } }) }))
const controller = transferableAbortController()
vi.stubGlobal('AbortController', controller.constructor)
vi.stubGlobal('AbortSignal', controller.signal.constructor)
afterAll(() => vi.unstubAllGlobals())

const baseUrl = 'https://rearm.test/api/v1/admin'
const principalId = 'rearm-admin'
function wrapper({ children }: PropsWithChildren) {
  return <ApiProvider session={{ baseUrl, cacheIdentity: 'rearm-admin:1', principalId }}>
    <OperationalContext.Provider value={operational}><RecoveryOperationProvider>{children}</RecoveryOperationProvider></OperationalContext.Provider>
  </ApiProvider>
}
const status = { bot_id: 'bot-a', control_version: 9, acknowledged_version: 9, desired_state: 'stopped', running: false,
  observed_session: null, session: null, owner_available: true, phase: 'halted', server_time: new Date().toISOString(),
  owner_identity: null, process_identity: null, actions: {}, recovery: null }
const operational = { status: { phase: 'ready', data: status, error: null, refreshing: false },
  refreshStatus: async () => ({ data: status, isSuccess: true }) } as unknown as OperationalContextValue

const checkOperation = { action: 'drawdown_rearm_check', id: 'check-1', status: 'succeeded', stage: 'review_required',
  can_recover: true, confirmation_token: 'secret-rearm-review', expires_at: new Date(Date.now() + 60_000).toISOString(),
  trading_state: 'stopped', created_at: new Date().toISOString(), updated_at: new Date().toISOString(),
  detail: 'Ready for drawdown review', label: 'Ready for drawdown review', proposed_changes: [], repaired_positions: [],
  blockers: [], verification: { scope: 'verified_checkpoint',
    drawdown: { controllers: { 'BTC-USDT': { pnl_quote: '-15.5', peak_quote: '10', drawdown_quote: '25.5', limit_quote: '50', within_limit: true } },
      global_drawdown: { pnl_quote: '-15.5', peak_quote: '12', drawdown_quote: '27.5', limit_quote: '60', within_limit: true },
      marks: {}, within_limits: true } } }
const rearmOperation = { ...checkOperation, action: 'drawdown_rearm', id: 'rearm-1', status: 'succeeded', stage: 'rearmed',
  can_recover: false, confirmation_token: null, expires_at: null, detail: 'Drawdown re-armed', label: 'Drawdown re-armed' }

describe('useDrawdownRearm', () => {
  it('checks, reviews the valued drawdown, confirms re-arm with the same version, and never starts trading', async () => {
    const writes: Array<{ url: string; body: unknown; key: string | null }> = []
    let checked = false
    server.use(
      http.get(`${baseUrl}/status`, () => HttpResponse.json(status)),
      http.get(`${baseUrl}/risk/drawdown`, () => HttpResponse.json({ halted: true, control_version: 9,
        check_available: !checked, reset_available: checked, blockers: [], operation: null, cause: null })),
      http.get(`${baseUrl}/recovery/operations/:id`, ({ params }) => HttpResponse.json(params.id === 'check-1' ? checkOperation : rearmOperation)),
      http.post(`${baseUrl}/risk/drawdown/check`, async ({ request }) => {
        writes.push({ url: new URL(request.url).pathname, body: await request.json(), key: request.headers.get('Idempotency-Key') })
        checked = true
        return HttpResponse.json({ ...checkOperation, status: 'accepted', stage: 'queued', confirmation_token: null, expires_at: null }, { status: 202 })
      }),
      http.post(`${baseUrl}/risk/drawdown/rearm`, async ({ request }) => {
        writes.push({ url: new URL(request.url).pathname, body: await request.json(), key: request.headers.get('Idempotency-Key') })
        return HttpResponse.json({ ...rearmOperation, status: 'accepted', stage: 'queued' }, { status: 202 })
      }),
    )
    const { result } = renderHook(useDrawdownRearmOperationContext, { wrapper })
    await waitFor(() => expect(result.current.checkAvailable).toBe(true))
    await act(async () => { await result.current.check() })
    await waitFor(() => expect(result.current.reviewAvailable).toBe(true))
    expect(result.current.checkReceipt.data?.confirmation_token).toBeNull()
    expect(result.current.viewModel.valuation).toMatchObject({ scope: 'verified_checkpoint', withinLimits: true,
      global: { drawdown: '27.5', limit: '60' } })
    expect(result.current.viewModel.stage).toBe('review_required')
    await act(async () => { await result.current.confirmRearm() })
    await waitFor(() => expect(result.current.completed).toBe(true))
    expect(writes[0]).toMatchObject({ url: '/api/v1/admin/risk/drawdown/check', body: { expected_version: 9 } })
    expect(writes[1]).toMatchObject({ url: '/api/v1/admin/risk/drawdown/rearm',
      body: { expected_version: 9, check_id: 'check-1', confirmation_token: 'secret-rearm-review' } })
    expect(writes.every(({ key }) => key)).toBe(true)
    expect(result.current.viewModel.rearmed).toBe(true)
    expect(result.current.viewModel.stage).toBe('rearmed')
  })

  it('retries a timed out check with the same body and idempotency key', async () => {
    const attempts: Array<{ body: unknown; key: string | null }> = []
    server.use(
      http.get(`${baseUrl}/status`, () => HttpResponse.json(status)),
      http.get(`${baseUrl}/risk/drawdown`, () => HttpResponse.json({ halted: true, control_version: 9,
        check_available: true, reset_available: false, blockers: [], operation: null, cause: null })),
      http.post(`${baseUrl}/risk/drawdown/check`, async ({ request }) => {
        attempts.push({ body: await request.json(), key: request.headers.get('Idempotency-Key') })
        return attempts.length === 1
          ? HttpResponse.json({ detail: 'temporary' }, { status: 503 })
          : HttpResponse.json({ ...checkOperation, status: 'accepted', stage: 'queued', confirmation_token: null, expires_at: null }, { status: 202 })
      }),
      http.get(`${baseUrl}/recovery/operations/:id`, () => HttpResponse.json(checkOperation)),
    )
    const { result } = renderHook(useDrawdownRearmOperationContext, { wrapper })
    await waitFor(() => expect(result.current.checkAvailable).toBe(true))
    await act(async () => { await expect(result.current.check()).rejects.toThrow() })
    await act(async () => { await result.current.retryCheck() })
    expect(attempts).toHaveLength(2)
    expect(attempts[1]).toEqual(attempts[0])
  })

  it('retries an unknown re-arm outcome with the same body and idempotency key', async () => {
    const writes: Array<{ body: unknown; key: string | null }> = []
    server.use(
      http.get(`${baseUrl}/status`, () => HttpResponse.json(status)),
      http.get(`${baseUrl}/risk/drawdown`, () => HttpResponse.json({ halted: true, control_version: 9,
        check_available: false, reset_available: true, blockers: [], operation: null, cause: null })),
      http.get(`${baseUrl}/recovery/operations/:id`, ({ params }) => HttpResponse.json(params.id === 'check-1' ? checkOperation : rearmOperation)),
      http.post(`${baseUrl}/risk/drawdown/rearm`, async ({ request }) => {
        writes.push({ body: await request.json(), key: request.headers.get('Idempotency-Key') })
        return writes.length === 1
          ? HttpResponse.json({ detail: 'unknown re-arm result' }, { status: 503 })
          : HttpResponse.json({ ...rearmOperation, status: 'accepted', stage: 'queued' }, { status: 202 })
      }),
    )
    const { result } = renderHook(useDrawdownRearmOperationContext, { wrapper })
    await waitFor(() => expect(result.current.viewModel.summary).toBeDefined())
    await act(async () => { await expect(result.current.confirmRearm()).rejects.toThrow('rearm_check_not_reviewable') })
    // Seed a reviewable check receipt the controller adopts from the tracked receipts.
    rememberAcceptedReceipt({ apiBaseUrl: baseUrl, principalId, botId: 'bot-a' }, { kind: 'recovery', id: 'check-1' })
    await waitFor(() => expect(result.current.reviewAvailable).toBe(true))
    await act(async () => { await expect(result.current.confirmRearm()).rejects.toThrow() })
    expect(result.current.canRetryRearm).toBe(true)
    await act(async () => { await result.current.retryRearm() })
    expect(writes).toHaveLength(2)
    expect(writes[1]).toEqual(writes[0])
    expect(writes[0].body).toMatchObject({ expected_version: 9, check_id: 'check-1', confirmation_token: 'secret-rearm-review' })
  })

  it('releases tracked technical recovery receipts instead of locking the re-arm review', async () => {
    const technicalOperation = { action: 'recovery_check', id: 'tech-1', status: 'succeeded', stage: 'review_required',
      can_recover: true, confirmation_token: 'secret-technical', expires_at: new Date(Date.now() + 60_000).toISOString(),
      trading_state: 'stopped', created_at: new Date().toISOString(), updated_at: new Date().toISOString(),
      detail: 'Review required', label: 'Check Recovery', proposed_changes: [], repaired_positions: [], blockers: [] }
    server.use(
      http.get(`${baseUrl}/status`, () => HttpResponse.json(status)),
      http.get(`${baseUrl}/risk/drawdown`, () => HttpResponse.json({ halted: true, control_version: 9,
        check_available: true, reset_available: false, blockers: [], operation: null, cause: null })),
      http.get(`${baseUrl}/recovery`, () => HttpResponse.json({ halted: true, control_version: 9,
        check_available: true, reset_available: true, blockers: [], operation: null, cause: null })),
      http.get(`${baseUrl}/recovery/operations/:id`, ({ params }) => HttpResponse.json(params.id === 'tech-1' ? technicalOperation : checkOperation)),
    )
    rememberAcceptedReceipt({ apiBaseUrl: baseUrl, principalId, botId: 'bot-a' }, { kind: 'recovery', id: 'tech-1' })
    const { result } = renderHook(() => ({ recovery: useRecoveryOperationContext(), rearm: useDrawdownRearmOperationContext() }), { wrapper })
    await waitFor(() => expect(result.current.recovery.checkReceipt.data?.id).toBe('tech-1'))
    await waitFor(() => { expect(result.current.rearm.operation?.id ?? 'released').not.toBe('tech-1') })
    expect(result.current.rearm.checkAvailable).toBe(true)
  })
})
