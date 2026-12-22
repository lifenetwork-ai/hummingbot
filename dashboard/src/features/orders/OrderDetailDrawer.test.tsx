import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import type { components } from '../../core/api/schema'
import { OrderDetailDrawer } from './OrderDetailDrawer'

describe('OrderDetailDrawer', () => {
  const sampleOrder: components['schemas']['OrderViewOutput'] = {
    id: 'ord-internal-123456789',
    exchange_order_id: 'ex-exchange-987654321',
    connector: 'okx',
    market: 'spot',
    pair: 'LIFE-USDT',
    side: 'BUY',
    price: '0.045000',
    amount: '1000',
    recorded_filled_amount: '0',
    recorded_remaining_amount: '1000',
    status: 'OPEN',
    failure_reason: null,
    exchange_error_code: null,
    creation_pending: false,
    leverage: 1,
    order_type: 'LIMIT',
    position: null,
    progress_basis: 'recorded_fills_only',
    created_at: '2026-11-10T00:00:00Z',
    updated_at: '2026-11-10T00:00:00Z',
  }

  it('renders BTC original, filled and remaining quantities in the order asset', () => {
    render(<OrderDetailDrawer open onClose={vi.fn()} order={{ ...sampleOrder, pair: 'BTC-USDT', amount: '0.00077758', recorded_filled_amount: '0.00057758', recorded_remaining_amount: '0.0002' }} />)
    expect(screen.getByText('0.00077758 BTC')).toBeInTheDocument()
    expect(screen.getByText('0.00057758 BTC')).toBeInTheDocument()
    expect(screen.getByText('0.00020000 BTC')).toBeInTheDocument()
    expect(screen.queryByText(/LIFE/)).not.toBeInTheDocument()
  })

  it('renders internal order ID and exchange order ID with copy buttons and hover titles', () => {
    const onClose = vi.fn()
    render(<OrderDetailDrawer open={true} onClose={onClose} order={sampleOrder} />)

    // Check internal order ID
    expect(screen.getByText('ord-internal-123456789')).toBeInTheDocument()
    expect(screen.getByTitle('ord-internal-123456789')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Copy internal order ID/ })).toBeInTheDocument()

    // Check exchange order ID
    expect(screen.getByText('ex-exchange-987654321')).toBeInTheDocument()
    expect(screen.getByTitle('ex-exchange-987654321')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Copy exchange order ID/ })).toBeInTheDocument()
  })

  it.each([
    ['exchange_expired_request', '50036', 'Order request expired'],
    ['exchange_price_limit', '51006', 'Order price rejected'],
    ['exchange_insufficient_funds', '51008', 'Insufficient available balance'],
    ['future_reason', null, 'future_reason'],
  ])('shows backend failure diagnostics from the detail response (%s)', (reason, code, label) => {
    const failedOrder = { ...sampleOrder, status: 'OrderFailure', failure_reason: reason, exchange_error_code: code }
    render(<OrderDetailDrawer open onClose={vi.fn()} order={sampleOrder} detail={{
      order: failedOrder, fills_url: "/fills", timeline: [], timeline_truncated: false,
    }} />)
    expect(screen.getByText('Failure reason')).toBeInTheDocument()
    expect(screen.getByText(label ?? "")).toBeInTheDocument()
    if (code) {
      expect(screen.getByText('Exchange error code')).toBeInTheDocument()
      expect(screen.getByText(code)).toBeInTheDocument()
    } else {
      expect(screen.queryByText('Exchange error code')).not.toBeInTheDocument()
    }
  })

  it('does not invent reason for a historical failure', () => {
    render(<OrderDetailDrawer open onClose={vi.fn()} order={{ ...sampleOrder, status: 'OrderFailure' }} />)
    expect(screen.getByText('OrderFailure')).toBeInTheDocument()
    expect(screen.queryByText('Failure reason')).not.toBeInTheDocument()
    expect(screen.queryByText('Exchange error code')).not.toBeInTheDocument()
  })

  it('calls onClose when close button is clicked', () => {
    const onClose = vi.fn()
    render(<OrderDetailDrawer open={true} onClose={onClose} order={sampleOrder} />)

    fireEvent.click(screen.getByLabelText('Close order details'))
    expect(onClose).toHaveBeenCalled()
  })
})
