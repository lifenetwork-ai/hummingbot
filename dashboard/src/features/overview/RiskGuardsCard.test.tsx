import { act, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { contextStatus } from '../../test/mocks/contextFixtures'
import { completionOverview } from '../../test/mocks/completionFixtures'
import { RiskGuardsCard } from './RiskGuardsCard'
import type { components } from '../../core/api/schema'

describe('Spot Outflow allowance', () => {
  const now = Date.parse('2026-11-10T00:00:00Z')
  const outflow: components['schemas']['SpotOutflowStatusOutput'] = {
    ready: true, stale: false, observed_at: new Date(now).toISOString(), buy_allowed: true, buy_limit_enabled: true,
    binding: null, reason_code: null, last_buy_denial: 'spot_outflow_limit',
    policy: { window_seconds: 3600, max_net_outflow_quote: '100', trading_pair: 'LIFE-USDT', fee_allowance_rate: '0.001' },
    recorded_net_outflow_quote: '60', reserved_quote: '3', remaining_quote: '7.25',
    pacing_window_ms: 900_000, pacing_limit_quote: '25',
    next_buy_required_quote: '10.01', next_buy_at_ms: now + 61_001,
    coverage_start_ms: null, window_start_ms: null, window_end_ms: null,
    non_usdt_fees: {}, pending_terminal_orders: 0, fill_count: 2,
  }

  beforeEach(() => { vi.useFakeTimers({ now }) })
  afterEach(() => { vi.useRealTimers() })

  it('shows spend and holds without threshold warnings or waits when the BUY limit is off', () => {
    const disabled = { ...outflow, buy_limit_enabled: false, recorded_net_outflow_quote: '130', remaining_quote: null }
    render(<RiskGuardsCard status={{ ...contextStatus, spot_outflow: disabled }} observation="fresh" />)
    expect(screen.getByText('Spot BUY limit off')).toBeInTheDocument()
    expect(screen.getByText('Recorded net outflow').nextElementSibling).toHaveTextContent('130.00 USDT')
    expect(screen.getByText('Reserved by open orders').nextElementSibling).toHaveTextContent('3.00 USDT')
    expect(screen.queryByText(/Remaining BUY allowance|Pacing limit|Estimated wait|Near Limit|All Policies Protected/)).not.toBeInTheDocument()
  })

  it('shows the effective allowance and a conditional wait for the last BUY including fees', () => {
    render(<RiskGuardsCard status={{ ...contextStatus, spot_outflow: outflow }} observation="fresh" />)

    expect(screen.getByText('Remaining BUY allowance').nextElementSibling).toHaveTextContent('7.25 USDT')
    expect(screen.getByText('Pacing limit').nextElementSibling).toHaveTextContent('25.00 USDT / 15 minutes')
    expect(screen.getByText(/Last Spot BUY/)).toHaveTextContent('10.01 USDT including fees')
    expect(screen.getByText(/Estimated wait/)).toHaveTextContent('01:02')
    expect(screen.getByText(/no new fills and unchanged reservations/i)).toBeInTheDocument()
    expect(screen.queryByText(/cap reached/i)).not.toBeInTheDocument()

    act(() => vi.advanceTimersByTime(2000))
    expect(screen.getByText(/Estimated wait/)).toHaveTextContent('01:00')
    act(() => vi.advanceTimersByTime(60_000))
    expect(screen.getByText(/Awaiting a fresh allowance/)).toBeInTheDocument()
    expect(screen.queryByText(/Buying permitted|00:00$/)).not.toBeInTheDocument()
  })

  it('distinguishes zero allowance from missing data and leaves unknown waits open', () => {
    const unpaced = { ...outflow, buy_allowed: false, pacing_window_ms: null, pacing_limit_quote: null, next_buy_at_ms: null, remaining_quote: '0' }
    const { rerender } = render(<RiskGuardsCard status={{ ...contextStatus, spot_outflow: unpaced }} observation="fresh" />)
    expect(screen.getByText('Remaining BUY allowance').nextElementSibling).toHaveTextContent('0.00 USDT')
    expect(screen.queryByText('Pacing limit')).not.toBeInTheDocument()
    expect(screen.getByText(/Estimated wait unavailable/)).toBeInTheDocument()

    rerender(<RiskGuardsCard status={{ ...contextStatus, spot_outflow: { ...unpaced, next_buy_required_quote: null, remaining_quote: null } }} observation="fresh" />)
    expect(screen.getByText('Remaining BUY allowance').nextElementSibling).toHaveTextContent('—')
    expect(screen.queryByText(/Last Spot BUY/)).not.toBeInTheDocument()
  })

  it.each([
    { stale: true }, { ready: false }, { observed_at: null }, { observed_at: 'invalid' },
    { observed_at: new Date(now + 1000).toISOString() }, { pending_terminal_orders: 1 },
    { last_buy_denial: null }, { next_buy_required_quote: null }, { remaining_quote: null },
    { next_buy_at_ms: Number.NaN }, { reason_code: 'spot_outflow_reconciling' },
    { next_buy_required_quote: '0' }, { remaining_quote: 'invalid' },
  ])('withholds an unsafe estimate for %o', (override) => {
    render(<RiskGuardsCard status={{ ...contextStatus, spot_outflow: { ...outflow, ...override } }} observation="fresh" />)
    expect(screen.queryByText(/01:02|Buying permitted|NaN/)).not.toBeInTheDocument()
  })

  it('hides the last allowance and estimate when status is stale', () => {
    render(<RiskGuardsCard status={{ ...contextStatus, spot_outflow: outflow }} observation="stale" />)
    expect(screen.queryByText(/7\.25 USDT|Estimated wait|Last Spot BUY/)).not.toBeInTheDocument()
  })
})

describe('RiskGuardsCard evidence boundaries', () => {
  it('does not infer safety or fabricate utilization/thresholds when policy observations are absent', () => {
    render(<RiskGuardsCard status={contextStatus} observation="fresh" />)

    // Missing market and policy observations remain unverified.
    expect(screen.getByText('— violations · 0 of 2 rules checked · 2 unverified')).toBeInTheDocument()
    expect(screen.getByText('Rule 1 · Drawdown')).toBeInTheDocument()
    expect(screen.getByText('Rule 2 · Spot Outflow')).toBeInTheDocument()
    expect(screen.queryByText('Safe')).not.toBeInTheDocument()
    expect(screen.queryByText('Allowed')).not.toBeInTheDocument()

    // Do not fabricate threshold / utilization percentage when data is missing
    expect(screen.queryByText('80%')).not.toBeInTheDocument()
    expect(screen.queryByText('8%')).not.toBeInTheDocument()
    expect(screen.queryByText(/Threshold: /)).not.toBeInTheDocument()
  })

  it('points administrators to the reviewed re-arm path only for a covered Demo drawdown blocker', () => {
    const statusWithDrawdownStop = {
      ...contextStatus,
      drawdown: {
        breached_controller_id: null, controllers: {}, enabled: true,
        fees: 'executor_and_held_trade_quote_fees', funding: 'excluded',
        global_drawdown_quote: '55', max_global_drawdown_quote: '50',
        observed_at: '2026-11-11T00:00:00Z', operator_action_required: true,
        ready: true, reason_code: 'drawdown_global_limit', stale: false, scope: {},
        detail: 'Global drawdown limit reached',
      },
    } as unknown as components['schemas']['StatusResponseOutput']

    const { rerender } = render(<RiskGuardsCard status={statusWithDrawdownStop} observation="fresh" />)
    expect(screen.getByText('Blocker: drawdown_global_limit')).toBeInTheDocument()
    expect(screen.getByText(/A reviewed re-arm is available for this Demo drawdown stop/i)).toBeInTheDocument()

    // Other blocker reasons do not claim a re-arm path.
    rerender(<RiskGuardsCard status={{
      ...statusWithDrawdownStop,
      drawdown: { ...statusWithDrawdownStop.drawdown!, reason_code: 'drawdown_checkpoint_invalid' },
    } as unknown as components['schemas']['StatusResponseOutput']} observation="fresh" />)
    expect(screen.queryByText(/A reviewed re-arm is available/i)).not.toBeInTheDocument()
  })

  it('shows quote deviation, mode, blocker and missing backend threshold without relying on a tooltip', () => {
    const statusWithQuoteGuard = {
      ...contextStatus,
      markets: [{
        market: 'spot',
        pair: 'LIFE-USDT',
        quote_guard: {
          book_observed_at: null,
          bootstrap: null,
          can_admit: true,
          data_quality: 'known_order_filtered',
          detail: null,
          deviation_bps: '12.5',
          enabled: true,
          evaluated_at: '2026-11-11T00:00:00Z',
          market_mid: null,
          mode: 'strict',
          qualification_pending: false,
          ready: true,
          reason_code: 'deviation_too_high',
          recovery_started_at: null,
          recovery_valid_samples: 0,
        },
      }],
    } as unknown as components['schemas']['StatusResponseOutput']

    render(<RiskGuardsCard status={statusWithQuoteGuard} observation="fresh" />)

    expect(screen.getAllByText(/12\.5000 bps/).length).toBe(2)
    expect(screen.getByText('strict')).toBeInTheDocument()
    expect(screen.getByText('Reported reason: deviation_too_high')).toBeInTheDocument()
    expect(screen.getByText(/Maximum deviation threshold is not reported/)).toBeInTheDocument()
  })

  it('keeps stale policy snapshots distinguishable from current permission to buy', () => {
    render(<RiskGuardsCard status={contextStatus} observation="stale" />)
    expect(screen.getByText(/0 of 2 rules checked · 2 unverified/)).toBeInTheDocument()
    expect(screen.queryByText('Buying permitted per policy.')).not.toBeInTheDocument()
  })

  it('renders market policies with inventory skew account_cash scope and blocker from completionOverview', () => {
    const policyWithDiagnosis = [
      {
        ...completionOverview.risk.marketPolicies[0]!,
        sideEvidence: {
          BUY: {
            state: 'blocked' as const,
            detail: 'BUY restricted',
            order_count: 0,
            proposed_count: 0,
            pending_create_count: 0,
            pending_cancel_count: 0,
            reason_codes: ['inventory_restricted'],
            diagnosis: {
              skew_sizing: null,
              stage: 'trading_conditions' as const,
              source: 'controller_observation' as const,
              error_type: null,
              observed_seconds: 25,
              next_action: 'Review inventory; do not relax guards.',
            },
          },
          SELL: {
            state: 'working' as const,
            detail: 'SELL observed',
            order_count: 1,
            proposed_count: null,
            pending_create_count: 0,
            pending_cancel_count: 0,
            reason_codes: [],
            diagnosis: null,
          },
        },
      },
    ]

    render(<RiskGuardsCard marketPolicies={policyWithDiagnosis} observation="fresh" />)

    // Market header (in details accordion)
    expect(screen.getByText(/LIFE-USDT/)).toBeInTheDocument()
    expect(screen.getByText(/\(spot · okx\)/)).toBeInTheDocument()

    // Blocker reason
    expect(screen.getAllByText(/inventory_restricted/)[0]).toBeInTheDocument()

    // Inventory skew details & scope
    expect(screen.getByText(/scope: account_cash/)).toBeInTheDocument()
    expect(screen.getAllByText(/0\.000000001/).length).toBeGreaterThanOrEqual(1)

    // Guidance from backend
    expect(screen.getByText(/Recommended action:/)).toBeInTheDocument()
    expect(screen.getByText(/Review inventory; do not relax guards/)).toBeInTheDocument()

    // Ensure no fake utilization threshold is present
    expect(screen.queryByText('8%')).not.toBeInTheDocument()
    expect(screen.queryByText('80%')).not.toBeInTheDocument()
  })
})
