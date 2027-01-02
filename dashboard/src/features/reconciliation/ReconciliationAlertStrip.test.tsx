import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { ReconciliationAlertStrip } from './ReconciliationAlertStrip'
import { useReconciliationQuickAction } from './useReconciliationQuickAction'

vi.mock('@tanstack/react-router', () => ({
  Link: ({ children, to }: { children: React.ReactNode; to: string }) => <a href={to}>{children}</a>,
}))
vi.mock('./useReconciliationQuickAction')

function mockSummary(state: string | null, old = false, previousState?: string) {
  vi.mocked(useReconciliationQuickAction).mockReturnValue({
    available: true,
    summary: {
      state, previousState,
      finishedAt: old ? '2026-12-19T00:00:00Z' : null,
      isOverdue: old,
      overdueLabel: old ? '2d 0h ago' : null,
      reasons: [],
      needsAttention: old || state === 'unavailable' || state === 'incomplete',
    },
    isChecking: state === 'checking',
    canRequest: true,
    pendingRetry: false,
    lockReason: null,
    checkError: null,
    requestCheck: vi.fn(),
    hasLoaded: true,
  })
}

describe('ReconciliationAlertStrip', () => {
  it.each(['matched', 'incomplete'])('shows the stored %s outcome separately from the age', (state) => {
    mockSummary(state, true)
    render(<ReconciliationAlertStrip />)
    expect(screen.getByText(`Reconciliation ${state} · Last check 2d 0h ago`)).toBeInTheDocument()
  })

  it.each([['not_checked', 'Reconciliation not run yet'], [null, 'Reconciliation status unknown'], ['checking', 'Reconciliation in progress']])('does not mark %s as matched', (state, title) => {
    mockSummary(state)
    render(<ReconciliationAlertStrip alwaysShowOnOrders />)
    expect(screen.getByText(title)).toBeInTheDocument()
    expect(screen.queryByText('matched')).not.toBeInTheDocument()
  })
})

it('shows a previous read failure as history and offers a new check on Orders', () => {
  mockSummary('not_checked', false, 'unavailable')
  render(<ReconciliationAlertStrip alwaysShowOnOrders />)
  expect(screen.getByText('Current session not checked · Previous session unavailable')).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Request Reconciliation' })).toBeEnabled()
})
