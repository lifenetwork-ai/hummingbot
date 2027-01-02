import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { reconciliationReceipt } from '../../test/mocks/receiptFixtures'
import { ReconciliationPanel } from './ReconciliationPanel'

describe('ReconciliationPanel', () => {
  it('keeps an old matched outcome separate from the age warning', () => {
    render(<ReconciliationPanel receipt={{
      ...reconciliationReceipt,
      report: {
        ...reconciliationReceipt.report,
        state: 'matched',
        finished_at: new Date(Date.now() - 25 * 60 * 60 * 1000).toISOString(),
        markets: [],
      },
    }} />)

    expect(screen.getByText('Overdue (>24h)')).toBeInTheDocument()
    expect(screen.getByText('Outcome: Fully Matched')).toBeInTheDocument()
    expect(screen.getByText('Latest completed check is over 24 hours old')).toBeInTheDocument()
    expect(screen.queryByText(/connector unavailable when/i)).not.toBeInTheDocument()
  })

  it.each(['check_timeout', 'authenticated_connector_unavailable'])('describes unavailable check by reported reason %s', (reason) => {
    render(<ReconciliationPanel receipt={{
      ...reconciliationReceipt,
      report: {
        ...reconciliationReceipt.report,
        state: 'unavailable',
        finished_at: new Date().toISOString(),
        markets: [{ ...reconciliationReceipt.report.markets[0], state: 'unavailable', reasons: [reason] }],
      },
    }} />)

    expect(screen.getByText('Outcome: Unavailable')).toBeInTheDocument()
    expect(screen.getByText(reason)).toBeInTheDocument()
    if (reason === 'authenticated_connector_unavailable') {
      expect(screen.getByText('Connector unavailable when this check ran')).toBeInTheDocument()
    } else {
      expect(screen.getByText('Reconciliation result unavailable')).toBeInTheDocument()
      expect(screen.queryByText(/connector unavailable when/i)).not.toBeInTheDocument()
    }
  })
})

it('labels a previous unavailable check even when the read failed before recording timestamps', () => {
  const check = { ...reconciliationReceipt, session_id: 'old',
    report: { ...reconciliationReceipt.report, state: 'unavailable' as const, started_at: null, finished_at: null, markets: [] } }
  render(<ReconciliationPanel currentSessionId="new" reconciliation={{ check, report: check.report }} />)
  expect(screen.getByRole('heading', { name: 'Previous session check' })).toBeInTheDocument()
  expect(screen.getByText('Unavailable')).toBeInTheDocument()
  expect(screen.getByText(/Requested/).querySelector('time')).toHaveAttribute('datetime', check.created_at)
  expect(screen.queryByText('Reconciliation result unavailable')).not.toBeInTheDocument()
})
