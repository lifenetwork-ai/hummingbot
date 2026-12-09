import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { DrawdownRearmView } from './DrawdownRearmView'
import { drawdownRearmCheckReceipt } from '../../test/mocks/receiptFixtures'
import type { RecoveryDecision, RecoveryOperation } from '../recovery/recovery'
import type { RearmOverview } from '../recovery/rearm'
import { deriveRearmViewModel } from '../recovery/rearm-view-model'

const allowedDecision: RecoveryDecision = { allowed: true }
const deniedDecision: RecoveryDecision = { allowed: false, reason: 'permission_required' }
const overview = { halted: true, check_available: true, reset_available: true, blockers: [], cause: null, operation: null, control_version: 9 } as RearmOverview

function renderView(props: {
  summary?: RearmOverview | null
  operation?: RecoveryOperation
  checkDecision?: RecoveryDecision
  reviewDecision?: RecoveryDecision
  hasAccess?: boolean
  canRetryCheck?: boolean
  isChecking?: boolean
  onCheckRearm?: () => Promise<unknown>
}) {
  const model = deriveRearmViewModel({
    permission: props.hasAccess ?? true,
    summary: props.summary ?? overview,
    operation: props.operation,
    checkDecision: props.checkDecision ?? allowedDecision,
    reviewDecision: props.reviewDecision ?? allowedDecision,
    canRetryCheck: props.canRetryCheck ?? false,
    canRetryRearm: false,
    isChecking: props.isChecking ?? false,
    isRearming: false,
    now: Date.now(),
  })
  const handlers = {
    onCheckRearm: props.onCheckRearm ?? vi.fn(async () => undefined),
    onRetryCheck: vi.fn(async () => undefined),
    onConfirmRearm: vi.fn(async () => undefined),
    onRetryRearm: vi.fn(async () => undefined),
    onRefresh: vi.fn(async () => undefined),
  }
  render(<DrawdownRearmView model={model} {...handlers} />)
  return handlers
}

describe('DrawdownRearmView', () => {
  it('denies entry without manage_recovery', () => {
    renderView({ hasAccess: false, checkDecision: deniedDecision, reviewDecision: deniedDecision })
    expect(screen.getByText(/Administrator Access Required/i)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /check re-arm/i })).not.toBeInTheDocument()
  })

  it('shows the server-valued drawdown review with an enabled confirm action', () => {
    const reviewable = { ...drawdownRearmCheckReceipt, expires_at: new Date(Date.now() + 300_000).toISOString() }
    renderView({ operation: reviewable as RecoveryOperation })
    expect(screen.getByText(/Drawdown Re-arm \(OKX Demo\)/i)).toBeInTheDocument()
    expect(screen.getByText('Global')).toBeInTheDocument()
    expect(screen.getByText('BTC-USDT')).toBeInTheDocument()
    expect(screen.getByText(/Every applicable drawdown is below its bound limit/i)).toBeInTheDocument()
    const confirm = screen.getByRole('button', { name: /confirm re-arm/i })
    expect(confirm).toBeEnabled()
  })

  it('exposes the lock reason when Check is not available (CTA availability)', () => {
    renderView({ checkDecision: { allowed: false, reason: 'drawdown_rearm_demo_only' }, reviewDecision: { allowed: false, reason: 'drawdown_rearm_demo_only' } })
    const check = screen.getByRole('button', { name: /check re-arm/i })
    expect(check).toBeDisabled()
    expect(check).toHaveAttribute('title', 'drawdown_rearm_demo_only')
    expect(screen.getByText('drawdown_rearm_demo_only')).toBeInTheDocument()
  })

  it('lists re-arm blockers with server detail and next action', () => {
    renderView({
      summary: { ...overview, check_available: false, blockers: [
        { code: 'drawdown_rearm_unsettled', detail: 'Orders still require reconciliation.', next_action: 'contact_support' },
      ] },
      checkDecision: { allowed: false, reason: 'check_unavailable' },
    })
    expect(screen.getByText('drawdown_rearm_unsettled')).toBeInTheDocument()
    expect(screen.getByText('Orders still require reconciliation.')).toBeInTheDocument()
    expect(screen.getByText('Next action: contact_support')).toBeInTheDocument()
  })

  it('reports a completed re-arm and keeps Start out of the panel', () => {
    renderView({ operation: { ...drawdownRearmCheckReceipt, action: 'drawdown_rearm', stage: 'rearmed',
      confirmation_token: null, expires_at: null, can_recover: false } as RecoveryOperation })
    expect(screen.getByText('Drawdown Re-armed')).toBeInTheDocument()
    expect(screen.getByText(/Trading remains STOPPED/i)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /start/i })).not.toBeInTheDocument()
  })

  it('invokes Check re-arm on click while available', async () => {
    const handlers = renderView({ onCheckRearm: vi.fn(async () => undefined) })
    fireEvent.click(screen.getByRole('button', { name: /check re-arm/i }))
    await vi.waitFor(() => expect(handlers.onCheckRearm).toHaveBeenCalled())
  })
})
