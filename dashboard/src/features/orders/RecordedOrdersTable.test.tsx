import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import type { components } from '../../core/api/schema'
import { RecordedOrdersTable } from './RecordedOrdersTable'

describe('RecordedOrdersTable', () => {
  const sampleOrder: components['schemas']['OrderViewOutput'] = {
    id: 'order-1234567890abcdef',
    exchange_order_id: 'ex-98765',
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

  it('keeps historical row assets and BTC precision independent of the active pair', () => {
    render(<RecordedOrdersTable orders={[{ ...sampleOrder, id: 'btc', pair: 'BTC-USDT', amount: '0.00077758', recorded_remaining_amount: '0.0002' }, sampleOrder]} onSelectOrder={vi.fn()} />)
    expect(screen.getByText('0.00077758 BTC')).toBeInTheDocument()
    expect(screen.getAllByText('1,000.0000 LIFE').length).toBeGreaterThan(0)
    expect(screen.queryByText('0.0008 LIFE')).not.toBeInTheDocument()
  })

  it('renders order ID truncated with full ID in title for hover and has copy button', () => {
    const onSelect = vi.fn()
    render(<RecordedOrdersTable orders={[sampleOrder]} onSelectOrder={onSelect} />)

    // Truncated display text
    expect(screen.getByText('order-12…')).toBeInTheDocument()

    // Title attribute for native hover tooltip
    const idWrapper = screen.getByTitle('order-1234567890abcdef')
    expect(idWrapper).toBeInTheDocument()

    // Copy button exists with accessible label
    const copyBtn = screen.getByRole('button', { name: /Copy order ID/ })
    expect(copyBtn).toBeInTheDocument()
  })

  it('shows confirmed failure reasons and leaves unknown historical failures unchanged', () => {
    render(<RecordedOrdersTable orders={[
      { ...sampleOrder, id: 'known', status: 'OrderFailure', failure_reason: 'exchange_insufficient_funds', exchange_error_code: '51008' },
      { ...sampleOrder, id: 'local', status: 'OrderFailure', failure_reason: 'prepared_no_transport' },
      { ...sampleOrder, id: 'historical', status: 'OrderFailure' },
      { ...sampleOrder, id: 'new-code', status: 'OrderFailure', failure_reason: 'future_reason' },
      { ...sampleOrder, id: 'code-only', status: 'OrderFailure', exchange_error_code: '51006' },
    ]} onSelectOrder={vi.fn()} />)
    expect(screen.getByText('Insufficient available balance')).toBeInTheDocument()
    expect(screen.getByText('Order stopped before submission')).toBeInTheDocument()
    expect(screen.getByText('future_reason')).toBeInTheDocument()
    expect(screen.getByText('Exchange error 51006')).toBeInTheDocument()
    expect(screen.getAllByText('OrderFailure')).toHaveLength(5)
  })

  it('calls onSelectOrder when detail button is clicked', () => {
    const onSelect = vi.fn()
    render(<RecordedOrdersTable orders={[sampleOrder]} onSelectOrder={onSelect} />)

    fireEvent.click(screen.getByRole('button', { name: 'View' }))
    expect(onSelect).toHaveBeenCalledWith(sampleOrder)
  })
})
