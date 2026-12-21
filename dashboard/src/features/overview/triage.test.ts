import { describe, expect, it } from 'vitest'
import type { components } from '../../core/api/schema'
import type { OverviewModel } from './model'
import type { CapitalRiskView, LiquidityMarketView, MandateView } from './supplement'
import { deriveTriageFinding } from './triage'

function makeBaseInputs() {
  const model = {
    observation: { status: 'fresh' },
    risk: {
      drawdown: null,
      spotOutflow: null,
    },
    accounts: [],
  } as unknown as OverviewModel

  const mandate = {
    profileId: 'sideways',
    selection: 'random',
    randomStep: '#14',
    marketMode: 'Spot',
    activeMarketMode: 'spot',
    durationMode: 'until_stopped',
    timeRemainingSeconds: null,
    totalSessionSeconds: null,
    running: true,
    operationalStatus: 'RUNNING',
    observedAt: '2026-12-18T08:16:00Z',
    capitalAllocated: { available: false, reason: null },
    riskLimits: [],
  } as unknown as MandateView

  const capital = {
    positions: [],
    netPosition: { pair: null, side: 'FLAT', amount: '0', inventoryLimit: null, pnlUsdt: null, observed: true },
    portfolio: { available: false, reason: null },
    sessionDelta: { available: false, reason: null },
    fees: { available: false, reason: null },
    holdBenchmark: { available: false, reason: null },
    balances: [],
    guardsSummary: { status: 'ok', headline: 'All limits are stable', violationCount: 0, totalCount: 0, available: true },
  } as unknown as CapitalRiskView

  return { model, mandate, capital }
}

describe('deriveTriageFinding', () => {
  it('returns normal severity when guards, quoting, positions, and reconciliation are healthy', () => {
    const { model, mandate, capital } = makeBaseInputs()
    const finding = deriveTriageFinding({
      statusData: null,
      model,
      mandate,
      liquidityMarkets: [],
      capital,
      reconciliation: null,
    })
    expect(finding.severity).toBe('normal')
    expect(finding.what).toContain('healthy')
  })

  it.each([
    { buyOrderCount: 0, sellOrderCount: 3, side: 'SELL' },
    { buyOrderCount: 3, sellOrderCount: 0, side: 'BUY' },
    { buyOrderCount: 0, sellOrderCount: 0, side: null },
    { buyOrderCount: null, sellOrderCount: null, side: null },
  ])('reports outflow separately from observed quote sides and coverage ($side)', ({ buyOrderCount, sellOrderCount, side }) => {
    const { model, mandate, capital } = makeBaseInputs()
    model.risk.spotOutflow = {
      ready: true,
      stale: false,
      buy_allowed: false,
      recorded_net_outflow_quote: '490.00',
      reserved_quote: '10.00',
      reason_code: 'spot_outflow_buy_blocked',
      policy: {
        max_net_outflow_quote: '500.00',
        window_seconds: 3600,
      },
    } as unknown as OverviewModel['risk']['spotOutflow']

    capital.positions = [
      {
        market: 'perpetual',
        pair: 'BTC-USDT',
        side: 'LONG',
        amount: '0.08700000',
        entry: '68261',
        pnlUsdt: '-743.51',
        marginUsdt: null,
        liqPrice: null,
        inventoryLimit: null,
        stale: true,
        observedAt: '2026-11-22T08:51:09Z',
      },
    ]

    const spotLiquidity = {
      market: 'spot',
      pair: 'BTC-USDT',
      twoSided: false,
      buyOrderCount,
      sellOrderCount,
      coverageFraction: 0.421,
      coverageTargetFraction: 0.99,
    } as unknown as LiquidityMarketView

    const statusData = {
      markets: [
        {
          market: 'spot',
          pair: 'BTC-USDT',
          quote_guard: {
            ready: false,
            deviation_bps: '13.57',
            mode: 'strict',
            reason_code: 'guard_recovering',
          },
        },
      ],
    } as unknown as components['schemas']['StatusResponseOutput']

    const finding = deriveTriageFinding({
      statusData,
      model,
      mandate,
      liquidityMarkets: [spotLiquidity],
      capital,
      reconciliation: {
        state: 'unavailable',
        finishedAt: '2026-12-09T12:27:43Z',
        isOverdue: true,
        overdueLabel: '9d 0h ago',
        reasons: ['authenticated_connector_unavailable'],
      },
    })

    expect(finding.severity).toBe('action')
    expect(finding.what).toContain('Spot Outflow is blocking new Spot BUY orders')
    expect(finding.what).toContain('reserved')
    expect(finding.what).not.toContain('causing')
    expect(finding.what).not.toContain('pulling')
    expect(finding.impact).not.toContain('SELL orders continue working')
    expect(finding.what).toContain('rolling 1 hour window')
    if (side) expect(finding.what).toContain(`ONE-SIDED (${side} only)`)
    else expect(finding.what).not.toContain('ONE-SIDED')
    expect(finding.what).toContain('42.1%')
    expect(finding.what).toContain('Quote Guard is re-verifying')
    expect(finding.what).toContain('Exchange Reconciliation is unavailable (9d 0h ago)')
    expect(finding.what).toContain('Retained Perpetual position data is STALE')
    expect(finding.doNot.join(' ')).toContain('stop the session')
    expect(finding.blockers.length).toBeGreaterThanOrEqual(2)
  })
})
