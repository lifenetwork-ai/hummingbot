import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { CapitalRiskCard, RiskLimitsList } from './CapitalRiskCard'
import type { CapitalRiskView, MandateLimitRow } from './supplement'

vi.mock('@tanstack/react-router', () => ({
  Link: ({ children, to, className }: { children?: React.ReactNode; to?: string; className?: string }) => (
    <a href={to ?? '#'} className={className}>
      {children}
    </a>
  ),
}))

function baseView(overrides: Partial<CapitalRiskView> = {}): CapitalRiskView {
  return {
    positions: [
      {
        market: 'perpetual',
        pair: 'LIFE-USDT',
        side: 'LONG',
        amount: '46100',
        entry: '0.04215',
        pnlUsdt: '-322.70',
        marginUsdt: '970.40',
        liqPrice: '0.03520',
        inventoryLimit: '50000',
      },
    ],
    netPosition: {
      pair: 'LIFE-USDT',
      side: 'LONG',
      amount: '46,100 LIFE',
      inventoryLimit: '50000',
      pnlUsdt: '-322.70',
      observed: true,
    },
    accountEquity: {
      available: true,
      stale: false,
      observedAt: '2026-11-18T10:12:00Z',
      value: { total_usd: '47610.85', currency: 'USD', source: 'okx_account_balance_total_eq' },
    },
    portfolio: {
      available: true,
      stale: false,
      observedAt: '2026-11-18T10:12:00Z',
      value: {
        usdt: '25000',
        life_usdt: '20000',
        other_assets_usdt: '2610.85',
        total_usdt: '47610.85',
        valuation: { currency: 'USDT', prices: [], valuation_mark: 'mark', valued_at: '2026-11-18T10:12:00Z' },
      },
    },
    sessionDelta: {
      available: true,
      stale: false,
      observedAt: '2026-11-18T10:12:00Z',
      value: {
        adjusted_for_transfers: false,
        baseline_at: '2026-11-18T08:00:00Z',
        baseline_total_usdt: '47937.60',
        net_transfers_usdt: null,
        pct: '-0.68',
        through_at: '2026-11-18T10:12:00Z',
        usdt: '-326.75',
      },
    },
    fees: { available: false, reason: 'unavailable' },
    holdBenchmark: { available: false, reason: 'unavailable' },
    balances: [],
    guardsSummary: {
      status: 'attention',
      headline: 'inventory_long: 46,100 / 50,000 LIFE',
      perpetualBuyPaused: true,
      violationCount: 1,
      totalCount: 4,
      available: true,
    },
    ...overrides,
  }
}

const sampleLimits: MandateLimitRow[] = [
  { ruleId: 'inventory_short', market: 'perpetual', current: '0', limit: '50000', status: 'ok', unit: 'LIFE' },
  { ruleId: 'drawdown_global', current: '210', limit: '2000', status: 'ok', unit: 'USDT' },
  { ruleId: 'drawdown_controller', market: 'spot', current: '450', limit: '1000', status: 'ok', unit: 'USDT' },
  { ruleId: 'drawdown_controller', market: 'perpetual', current: '720', limit: '1000', status: 'ok', unit: 'USDT' },
  { ruleId: 'inventory_gross', market: 'perpetual', current: '53000', limit: '60000', status: 'ok', unit: 'LIFE' },
  { ruleId: 'inventory_long', market: 'perpetual', current: '46100', limit: '50000', status: 'violated', unit: 'LIFE' },
  { ruleId: 'spot_outflow', market: 'spot', current: null, limit: '2500', status: 'unknown', unit: 'USDT' },
]

describe('CapitalRiskCard visual bento', () => {
  it('labels a disabled Spot ceiling without scoring its saved amount as a breach', () => {
    render(<RiskLimitsList limits={[
      { ruleId: 'spot_outflow', market: 'spot', current: '150', limit: '100', status: 'disabled', unit: 'USDT' },
    ]} />)
    expect(screen.getByText('Spot Outflow')).toBeInTheDocument()
    expect(screen.getByText('Disabled')).toBeInTheDocument()
    expect(screen.queryByText(/%|Violated/)).not.toBeInTheDocument()
  })

  it('renders asset allocation bar, bipolar inventory skew, liquidation buffer, and progressive 6-level risk matrix with market-scoped labels', () => {
    const openRisk = vi.fn()
    const openBalances = vi.fn()

    const { container } = render(
      <CapitalRiskCard
        view={baseView()}
        mode="foundation"
        riskLimits={sampleLimits}
        onOpenRiskGuards={openRisk}
        onViewBalances={openBalances}
      />,
    )

    // Card 1: USD equity + allocation bar + balances trigger
    expect(screen.getByText('47,610.85 USD')).toBeInTheDocument()
    expect(screen.getByRole('img', { name: 'Asset mix (USDT valuation)' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'View balances →' }))
    expect(openBalances).toHaveBeenCalledTimes(1)

    // Card 2: Bipolar inventory skew + liquidation buffer
    expect(screen.getByRole('img', { name: /Inventory skew: LONG 92% of cap/i })).toBeInTheDocument()
    expect(screen.getByText(/16\.5% from entry/)).toHaveClass('text-app-text')
    expect(screen.getByText('Current distance unavailable without mark price.')).toBeInTheDocument()

    // Card 3: Progressive 6-level heatmap matrix with distinct Spot vs Perp drawdown labels
    expect(screen.getByRole('list', { name: 'Risk rule utilization matrix' })).toBeInTheDocument()
    expect(screen.getByText('Spot Drawdown')).toBeInTheDocument()
    expect(screen.getByText('Perp Drawdown')).toBeInTheDocument()
    const levels = Array.from(container.querySelectorAll('ul[aria-label="Risk rule utilization matrix"] button'))
      .map((btn) => btn.getAttribute('data-risk-level'))
    expect(levels).toEqual(['l0', 'l1', 'l2', 'l3', 'l4', 'l5', 'unknown'])
    expect(screen.getByText('Perp Long Position Limit')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /Spot Drawdown/i }))
    expect(openRisk).toHaveBeenCalledWith('drawdown_controller::spot')
    fireEvent.click(screen.getByRole('button', { name: /Rule & policy details/i }))
    expect(openRisk).toHaveBeenCalledTimes(2)
  })
})

it('preserves a Perp violation without a utilization ratio in a Spot-only session', () => {
  const riskLimits = sampleLimits.map((limit) =>
    limit.ruleId === 'inventory_long' ? { ...limit, current: null } : limit,
  )
  render(<CapitalRiskCard view={baseView()} mode="foundation" riskLimits={riskLimits} activeMarketMode="spot" />)
  const tile = screen.getByRole('button', { name: /Perp Long Cap.*Violated/i })
  expect(tile).toHaveAttribute('data-risk-level', 'l5')
  expect(tile).toHaveClass('border-app-danger')
  expect(tile).not.toHaveTextContent('Inactive market')
})

describe('current liquidation distance', () => {
  it.each([
    { side: 'LONG' as const, markPrice: '8.2E-7', liqPrice: '8E-7', expected: '2.44% from mark', crossed: false },
    { side: 'LONG' as const, markPrice: '82', liqPrice: '80', expected: '2.44% from mark', crossed: false },
    { side: 'SHORT' as const, markPrice: '98', liqPrice: '100', expected: '2.04% from mark', crossed: false },
    { side: 'LONG' as const, markPrice: '79', liqPrice: '80', expected: '-1.27% from mark', crossed: true },
    { side: 'SHORT' as const, markPrice: '101', liqPrice: '100', expected: '-0.99% from mark', crossed: true },
    { side: 'LONG' as const, markPrice: '100', liqPrice: '99.999', expected: '<0.01% from mark', crossed: false },
    { side: 'SHORT' as const, markPrice: '100', liqPrice: '100.009', expected: '<0.01% from mark', crossed: false },
    { side: 'LONG' as const, markPrice: '100', liqPrice: '99.99', expected: '0.01% from mark', crossed: false },
    { side: 'LONG' as const, markPrice: '80', liqPrice: '80', expected: '0.00% from mark', crossed: true },
  ])('shows signed $side distance from a fresh mark $markPrice', ({ side, markPrice, liqPrice, expected, crossed }) => {
    const view = baseView()
    view.positions[0] = { ...view.positions[0], side, entry: '100', markPrice, liqPrice, stale: false }
    render(<CapitalRiskCard view={view} mode="foundation" riskLimits={sampleLimits} />)
    expect(screen.getByText(expected)).toBeInTheDocument()
    expect(screen.getByText('Liquidation distance from mark')).toBeInTheDocument()
    const thresholdWarning = screen.queryByText(/at or beyond the reported liquidation threshold/)
    if (crossed) {
      expect(thresholdWarning).toBeInTheDocument()
      expect(screen.getByText(expected)).toHaveClass('text-app-danger')
    } else {
      expect(thresholdWarning).not.toBeInTheDocument()
    }
  })

  it.each([
    { markPrice: null, stale: false, warning: 'Current distance unavailable without mark price.' },
    { markPrice: '82invalid', stale: false, warning: 'Current distance unavailable without mark price.' },
    { markPrice: 'NaN', stale: false, warning: 'Current distance unavailable without mark price.' },
    { markPrice: '0', stale: false, warning: 'Current distance unavailable without mark price.' },
    { markPrice: '-82', stale: false, warning: 'Current distance unavailable without mark price.' },
    { markPrice: '82', stale: true, warning: 'Current distance unavailable while position data is stale.' },
  ])('keeps the entry reference neutral with mark $markPrice and stale=$stale', ({ markPrice, stale, warning }) => {
    const view = baseView()
    view.positions[0] = { ...view.positions[0], entry: '100', liqPrice: '80', markPrice, stale }
    render(<CapitalRiskCard view={view} mode="foundation" riskLimits={sampleLimits} />)
    expect(screen.getByText('20.0% from entry')).toHaveClass('text-app-text')
    expect(screen.queryByText('Liquidation distance from mark')).not.toBeInTheDocument()
    expect(screen.getByText(warning)).toBeInTheDocument()
  })

  it('requires a valid liquidation price even when the mark is fresh', () => {
    const view = baseView()
    view.positions[0] = { ...view.positions[0], markPrice: '82', liqPrice: null, stale: false }
    render(<CapitalRiskCard view={view} mode="foundation" riskLimits={sampleLimits} />)
    expect(screen.getByText('Current distance unavailable without a valid liquidation price.')).toBeInTheDocument()
    expect(screen.queryByText('Liquidation distance from mark')).not.toBeInTheDocument()
  })
})
