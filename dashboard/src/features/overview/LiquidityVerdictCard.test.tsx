import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import type { LiquidityMarketView } from './supplement'
import { LiquidityVerdictCard } from './LiquidityVerdictCard'

function market(overrides: Partial<LiquidityMarketView> = {}): LiquidityMarketView {
  return {
    market: 'spot', pair: 'LIFE-USDT', twoSided: true,
    spreadActualBps: 20, spreadTargetBps: 30,
    bestBid: '0.04', bestAsk: '0.041', bidNotional: '100', askNotional: '100',
    buyOrderCount: 1, sellOrderCount: 1,
    coverageFraction: 0.995, totalTimeCoverageFraction: 0.999, coverageTargetFraction: 0.99,
    rollingCoverageAvailable: true, measurementReady: true, eligibleSeconds: 1700,
    restrictedSeconds: 40, eligibilityUnknownSeconds: 60, measurementReason: null, fullWindow: true,
    why: { elapsedSeconds: 1800, eligibleSeconds: 1700, notEligibleSeconds: 40, unknownSeconds: 60, quotingAbsentSeconds: 0, diagnosis: null },
    depth: { available: false, reason: null }, slippage: { available: false, reason: null },
    ...overrides,
  }
}

describe('LiquidityVerdictCard eligible coverage', () => {
  it('shows the eligible and total-time measures with restricted and unknown seconds', () => {
    render(<LiquidityVerdictCard markets={[market()]} mode="operator" />)
    expect(screen.getByText('TWO-SIDED')).toBeInTheDocument()
    expect(screen.queryByText('MET')).not.toBeInTheDocument()
    expect(screen.queryByText('NOT MET')).not.toBeInTheDocument()
    expect(screen.getByText(/Total-time coverage 99.9% · eligible coverage 99.5%/)).toBeInTheDocument()
    expect(screen.getByText(/restricted 00:40 · eligibility unknown 01:00/)).toBeInTheDocument()
  })

  it('does not qualify the target when backend measurement is not ready', () => {
    render(<LiquidityVerdictCard markets={[market({ measurementReady: false, measurementReason: 'eligibility_history_unavailable' })]} mode="operator" />)
    expect(screen.getByText('TWO-SIDED')).toBeInTheDocument()
    expect(screen.queryByText('INSUFFICIENT DATA')).not.toBeInTheDocument()
    expect(screen.getByText(/Target unqualified: eligibility_history_unavailable/)).toBeInTheDocument()
  })

  it('handles missing bestBid and null actual spread cleanly', () => {
    render(
      <LiquidityVerdictCard
        markets={[
          market({
            bestBid: null,
            spreadActualBps: null,
            spreadTargetBps: 8,
            buyOrderCount: 0,
            sellOrderCount: 1,
            twoSided: false,
          }),
        ]}
        mode="operator"
      />,
    )
    expect(screen.getByText('ONE-SIDED')).toBeInTheDocument()
    expect(screen.getByText('/ 8.00 bps')).toBeInTheDocument()
  })

  it.each([
    { bestBid: null, bestAsk: '0.041', side: 'SELL' as const },
    { bestBid: '0.04', bestAsk: null, side: 'BUY' as const },
  ])('keeps $side orders visible without inventing a midpoint', ({ bestBid, bestAsk, side }) => {
    const order = {
      side, price: bestBid ?? bestAsk, order_type: 'LIMIT_MAKER', state: 'OPEN' as const,
      remaining_quantity: '1', remaining_notional: bestBid ?? bestAsk,
    }
    render(<LiquidityVerdictCard
      markets={[market({
        bestBid, bestAsk, twoSided: false, buyOrderCount: bestBid ? 1 : 0, sellOrderCount: bestAsk ? 1 : 0,
        depth: { available: true, stale: false, observedAt: '2026-11-18T00:00:00Z', value: {
          basis: 'own_working_orders', reference_mid: '0', levels: [{ offset_bps: 25, bid_usdt: '1', ask_usdt: '1' }],
        } },
      })]}
      ordersByMarket={{ spot: [order] }}
      mode="operator"
    />)
    expect(screen.getByText(/Reference mid unavailable/)).toBeInTheDocument()
    expect(screen.getByRole('img', { name: /Ladder LIFE-USDT/ })).toBeInTheDocument()
    expect(screen.queryByRole('table', { name: /Incremental depth/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('group', { name: /Working order positions/ })).not.toBeInTheDocument()
  })

  it('does not infer ONE-SIDED from an unknown or stale order-count sample', () => {
    render(<LiquidityVerdictCard markets={[market({ twoSided: false, buyOrderCount: null, sellOrderCount: null })]} mode="operator" />)
    expect(screen.queryByText('ONE-SIDED')).not.toBeInTheDocument()
    expect(screen.getByText('QUOTE STATE UNKNOWN')).toBeInTheDocument()
  })

  it('labels confirmed zero orders as no active quotes', () => {
    render(<LiquidityVerdictCard markets={[market({ buyOrderCount: 0, sellOrderCount: 0 })]} mode="operator" />)
    expect(screen.getByText('NO ACTIVE QUOTES')).toBeInTheDocument()
  })

  it('auto-expands why panel when diagnosis is present', () => {
    render(
      <LiquidityVerdictCard
        markets={[
          market({
            twoSided: false,
            why: {
              elapsedSeconds: 1800,
              eligibleSeconds: 0,
              notEligibleSeconds: 1800,
              unknownSeconds: 0,
              quotingAbsentSeconds: 45,
              diagnosis: 'Check buy order balance',
            },
          }),
        ]}
        mode="operator"
      />,
    )
    expect(screen.getByText('Check buy order balance')).toBeInTheDocument()
    expect(screen.getByText('45s')).toBeInTheDocument()
  })

  it('renders depth ladder in incremental bands when depth data is available', () => {
    render(
      <LiquidityVerdictCard
        markets={[
          market({
            depth: {
              available: true,
              stale: false,
              observedAt: '2026-11-18T00:00:00Z',
              value: {
                basis: 'own_working_orders',
                reference_mid: '64960',
                levels: [
                  { offset_bps: 25, bid_usdt: '0.00', ask_usdt: '13.41' },
                  { offset_bps: 50, bid_usdt: '0.00', ask_usdt: '13.41' },
                  { offset_bps: 100, bid_usdt: '0.00', ask_usdt: '13.41' },
                ],
              },
            },
          }),
        ]}
        mode="operator"
      />,
    )
    expect(screen.getByText('Depth Ladder')).toBeInTheDocument()
    expect(screen.getByText('Value of the bot’s working orders by distance from mid price.')).toBeInTheDocument()
    expect(screen.getByRole('table', { name: 'Incremental depth by distance from mid' })).toBeInTheDocument()
    expect(screen.getByRole('columnheader', { name: 'Distance from mid' })).toBeInTheDocument()
    expect(screen.getByRole('columnheader', { name: 'BUY depth (USDT)' })).toBeInTheDocument()
    expect(screen.getByRole('columnheader', { name: 'SELL depth (USDT)' })).toBeInTheDocument()
    expect(screen.getByText('0–25 bps')).toBeInTheDocument()
    expect(screen.getByText('25–50 bps')).toBeInTheDocument()
    expect(screen.getByText('50–100 bps')).toBeInTheDocument()
    // In incremental mode, 13.41 is only in the first band; outer bands show 0.00
    expect(screen.getByText('13.41')).toBeInTheDocument()
    expect(screen.getAllByText('0.00').length).toBeGreaterThanOrEqual(2)
  })

  it('leaves confirmed empty BUY depth blank while preserving SELL depth', () => {
    const { container } = render(
      <LiquidityVerdictCard
        markets={[market({
          twoSided: false,
          bestBid: null,
          spreadActualBps: null,
          buyOrderCount: 0,
          sellOrderCount: 3,
          bidNotional: '0',
          depth: {
            available: true,
            stale: false,
            observedAt: '2026-11-18T00:00:00Z',
            value: {
              basis: 'own_working_orders',
              reference_mid: '47115',
              levels: [
                { offset_bps: 25, bid_usdt: '0.00', ask_usdt: '37.72' },
                { offset_bps: 50, bid_usdt: '0.00', ask_usdt: '47.15' },
                { offset_bps: 100, bid_usdt: '0.00', ask_usdt: '47.15' },
              ],
            },
          },
        })]}
        mode="operator"
      />,
    )

    expect(screen.getByTitle('Bot\'s best active bid price on the exchange')).toHaveTextContent('—')
    expect(screen.getByText('37.72')).toBeInTheDocument()
    const bands = container.querySelectorAll('tbody tr')
    expect(bands).toHaveLength(3)
    expect(Array.from(bands).map((band) => band.querySelectorAll('td')[0]?.textContent)).toEqual(['', '', ''])
    expect(Array.from(bands).map((band) => band.querySelectorAll('td')[1]?.textContent)).toEqual(['37.72', '9.43', '0.00'])
    expect(container.querySelector('.bg-gradient-to-l')).not.toBeInTheDocument()
  })

  it('renders incremental delta values when multi-tier liquidity is present', () => {
    render(
      <LiquidityVerdictCard
        markets={[
          market({
            depth: {
              available: true,
              stale: false,
              observedAt: '2026-11-18T00:00:00Z',
              value: {
                basis: 'own_working_orders',
                reference_mid: '64960',
                levels: [
                  { offset_bps: 25, bid_usdt: '10.00', ask_usdt: '20.00' },
                  { offset_bps: 50, bid_usdt: '30.00', ask_usdt: '50.00' },
                  { offset_bps: 100, bid_usdt: '60.00', ask_usdt: '90.00' },
                ],
              },
            },
          }),
        ]}
        mode="operator"
      />,
    )
    // Band 0-25: 10.00 / 20.00
    expect(screen.getByText('10.00')).toBeInTheDocument()
    expect(screen.getAllByText('20.00')).toHaveLength(2)
    // Band 25-50 delta: (30-10)=20.00 / (50-20)=30.00
    // Band 50-100 delta: (60-30)=30.00 / (90-50)=40.00
    expect(screen.getAllByText('30.00')).toHaveLength(2)
    expect(screen.getByText('40.00')).toBeInTheDocument()
  })

  it('uses a proportional aggregate when per-minute history is unavailable', () => {
    render(
      <LiquidityVerdictCard
        markets={[
          market({
            twoSided: false,
            why: {
              elapsedSeconds: 1800,
              eligibleSeconds: 158,
              notEligibleSeconds: 509,
              unknownSeconds: 1133,
              quotingAbsentSeconds: 0,
              diagnosis: null,
            },
          }),
        ]}
        mode="operator"
      />,
    )
    // Proportional aggregate is visible directly inline without expanding an accordion
    expect(screen.queryByRole('img', { name: '30-minute status timeline' })).not.toBeInTheDocument()
    expect(screen.getByRole('img', { name: 'Proportional coverage time breakdown' })).toBeInTheDocument()
    expect(screen.getByText('Time totals, not a minute-by-minute timeline')).toBeInTheDocument()
    expect(screen.getByText('(8.8%)')).toBeInTheDocument()
    expect(screen.getByText('(28.3%)')).toBeInTheDocument()
    expect(screen.getByText('(62.9%)')).toBeInTheDocument()
  })

  it('toggles the inline SLA explanation guide when clicking the Info button', () => {
    render(
      <LiquidityVerdictCard
        markets={[
          market({
            twoSided: false,
          }),
        ]}
        mode="operator"
      />,
    )
    expect(screen.queryByText('30-Minute Rolling SLA States')).not.toBeInTheDocument()
    const infoBtn = screen.getByLabelText('Toggle SLA state definitions')
    fireEvent.click(infoBtn)
    expect(screen.getByText('30-Minute Rolling SLA States')).toBeInTheDocument()
    expect(screen.getByText(/Time when the bot was eligible to quote/)).toBeInTheDocument()
    fireEvent.click(screen.getByText('Close'))
    expect(screen.queryByText('30-Minute Rolling SLA States')).not.toBeInTheDocument()
  })

  it('shows an aggregate coverage breakdown in foundation mode when minute history is unavailable', () => {
    render(
      <LiquidityVerdictCard
        markets={[
          market({
            twoSided: false,
            why: {
              elapsedSeconds: 1800,
              eligibleSeconds: 900,
              notEligibleSeconds: 600,
              unknownSeconds: 300,
              quotingAbsentSeconds: 0,
              diagnosis: null,
            },
          }),
        ]}
        mode="foundation"
      />,
    )
    expect(screen.queryByRole('img', { name: '30-minute status timeline' })).not.toBeInTheDocument()
    expect(screen.getByRole('img', { name: 'Proportional coverage time breakdown' })).toBeInTheDocument()
    expect(screen.getByText('(50.0%)')).toBeInTheDocument()
  })

  it('plots working orders on the price-axis tick strip around mid when snapshot orders are provided', () => {
    render(
      <LiquidityVerdictCard
        markets={[market({ bestBid: '0.04196', bestAsk: '0.04204', spreadActualBps: 19.05, spreadTargetBps: 25 })]}
        mode="foundation"
        ordersByMarket={{
          spot: [
            { side: 'BUY', price: '0.04196', remaining_quantity: '1000', remaining_notional: '41.96', order_type: 'LIMIT_MAKER', state: 'OPEN' },
            { side: 'SELL', price: '0.04204', remaining_quantity: '1000', remaining_notional: '42.04', order_type: 'LIMIT_MAKER', state: 'OPEN' },
          ],
        }}
      />,
    )
    expect(screen.getByRole('group', { name: /Working order positions around mid price/i })).toBeInTheDocument()
    const buyTick = screen.getByRole('button', { name: /BUY @ 0\.04196/i })
    expect(buyTick).toHaveAttribute('aria-pressed', 'false')
    fireEvent.click(buyTick)
    expect(buyTick).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: 'Unpin order detail' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Unpin order detail' }))
    expect(buyTick).toHaveAttribute('aria-pressed', 'false')
    expect(screen.getByRole('button', { name: /SELL @ 0\.04204/i })).toBeInTheDocument()
  })

  it('uses full width when a single market is present', () => {
    const { container } = render(<LiquidityVerdictCard markets={[market()]} mode="operator" />)
    expect(container.firstChild).not.toHaveClass('xl:grid-cols-2')
  })
})
