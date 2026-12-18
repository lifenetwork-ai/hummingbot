import { fireEvent, render, screen, within } from '@testing-library/react'
import type { ComponentProps } from 'react'
import { describe, expect, it, vi } from 'vitest'
import type { OverviewModel } from './model'
import type { LiquidityMarketView } from './supplement'
import { QuoteDetailsDialog } from './QuoteDetailsDialog'

const market: LiquidityMarketView = {
  market: 'spot',
  pair: 'BTC-USDT',
  twoSided: false,
  spreadActualBps: null,
  spreadTargetBps: 16.01,
  bestBid: null,
  bestAsk: '47115.7',
  bidNotional: '0',
  askNotional: '47.15',
  buyOrderCount: 0,
  sellOrderCount: 3,
  coverageFraction: null,
  totalTimeCoverageFraction: null,
  coverageTargetFraction: null,
  rollingCoverageAvailable: false,
  measurementReady: false,
  eligibleSeconds: 0,
  restrictedSeconds: 0,
  eligibilityUnknownSeconds: 0,
  measurementReason: null,
  fullWindow: null,
  why: { elapsedSeconds: 0, eligibleSeconds: 0, notEligibleSeconds: 0, unknownSeconds: 0, quotingAbsentSeconds: null, diagnosis: null },
  depth: { available: false, reason: null },
  slippage: { available: false, reason: null },
}

const orders: NonNullable<OverviewModel['markets'][number]['workingOrders']> = [
  { side: 'SELL', price: '47115.7', remaining_quantity: '0.0004', remaining_notional: '18.84628', order_type: 'LIMIT', state: 'OPEN' },
  { side: 'SELL', price: '47175', remaining_quantity: '0.0004', remaining_notional: '18.87', order_type: 'LIMIT', state: 'OPEN' },
  { side: 'SELL', price: '47245', remaining_quantity: '0.0002', remaining_notional: '9.449', order_type: 'LIMIT', state: 'PARTIALLY_FILLED' },
]

function renderDialog(overrides: Partial<ComponentProps<typeof QuoteDetailsDialog>> = {}) {
  const props: ComponentProps<typeof QuoteDetailsDialog> = {
    open: true,
    onClose: vi.fn(),
    market,
    orders,
    observedAt: '2026-12-09T03:11:00Z',
    ...overrides,
  }
  return { ...render(<QuoteDetailsDialog {...props} />), props }
}

describe('QuoteDetailsDialog', () => {
  it('shows current quote context and the six working-order columns with native units', () => {
    renderDialog()

    expect(screen.getByRole('dialog', { name: 'Quote details' })).toBeInTheDocument()
    expect(screen.getByText('Spot BTC-USDT')).toBeInTheDocument()
    expect(screen.getByText('0 working orders')).toBeInTheDocument()
    expect(screen.getByText('3 working orders')).toBeInTheDocument()
    expect(screen.getByText('Both working sides required')).toBeInTheDocument()
    expect(screen.getByText('No working BUY orders in this snapshot.')).toBeInTheDocument()

    const table = screen.getByRole('table', { name: 'Working orders for BTC-USDT' })
    expect(within(table).getAllByRole('columnheader').map((header) => header.textContent)).toEqual([
      'Side', 'Price (USDT)', 'Remaining qty (BTC)', 'Remaining value (USDT)', 'Type', 'Status',
    ])
    expect(within(table).getAllByRole('row')).toHaveLength(4)
    expect(within(table).getByText('Partially filled')).toBeInTheDocument()
    expect(within(table).getByText('18.85 USDT')).toBeInTheDocument()
  })

  it('distinguishes a confirmed empty snapshot from an unavailable snapshot', () => {
    const { rerender } = renderDialog({ orders: [] })
    expect(screen.getByText('No working orders in this snapshot.')).toBeInTheDocument()
    expect(screen.getByText('Current snapshot')).toBeInTheDocument()
    expect(screen.queryByRole('table')).not.toBeInTheDocument()

    rerender(<QuoteDetailsDialog open onClose={vi.fn()} market={market} orders={null} observedAt="2026-12-09T03:11:00Z" />)
    expect(screen.getByText('Current working orders could not be verified.')).toBeInTheDocument()
    expect(screen.queryByText('0 working orders')).not.toBeInTheDocument()
  })

  it('requires an observation time before presenting orders as current', () => {
    renderDialog({ observedAt: null })
    expect(screen.getByText('Current working orders could not be verified.')).toBeInTheDocument()
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
  })

  it('closes through the dialog close control and supports deep-linking to Orders', () => {
    const onOpenOrders = vi.fn()
    const { props } = renderDialog({ onOpenOrders })
    fireEvent.click(screen.getByRole('button', { name: /Open in Orders & fills/i }))
    expect(onOpenOrders).toHaveBeenCalledWith('spot')
    expect(props.onClose).toHaveBeenCalledOnce()
  })
})
