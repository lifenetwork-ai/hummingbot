import { describe, expect, it } from 'vitest'
import type { components } from '../../core/api/schema'
import { summarizeReconciliation } from '../../shared/utils/reconciliation'
import { reconciliationReceipt } from '../../test/mocks/receiptFixtures'
import type { OverviewModel } from './model'
import type { CapitalRiskView, LiquidityMarketView, MandateView } from './supplement'
import {
  applyQuoteRecoveryConfirmation,
  classifyMarketQuote,
  createQuoteRecoveryState,
  deriveTriageFinding,
} from './triage'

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
  const book = {
    market: 'spot', pair: 'LIFE-USDT', observation: 'fresh',
    buyOrderCount: 2, sellOrderCount: 2, twoSided: true,
  } as LiquidityMarketView

  it('keeps Watch for a current unavailable check but only escalates actual differences across sessions', () => {
    const inputs = { ...makeBaseInputs(), liquidityMarkets: [book] }
    const report = { ...reconciliationReceipt.report, state: 'unavailable' as const, markets: [], finished_at: null }
    const check = { ...reconciliationReceipt, session_id: 'first', report }
    const current = summarizeReconciliation({ check, report }, 'first')
    const previous = summarizeReconciliation({ check, report }, 'next')
    const mismatch = summarizeReconciliation({ check: { ...reconciliationReceipt, session_id: 'first' } }, 'next')
    expect(deriveTriageFinding({ ...inputs, reconciliation: current }).severity).toBe('watch')
    expect(deriveTriageFinding({ ...inputs, reconciliation: previous }).severity).toBe('normal')
    expect(deriveTriageFinding({ ...inputs, reconciliation: mismatch }).severity).toBe('action')
  })

  it.each(['inventory_skew_buy_suppressed', 'inventory_skew_buy_below_minimum'])(
    'keeps guard guidance when only the BUY reason %s is available', (reason) => {
      const idle = { pending: false, pendingCreateCount: 0, pendingCancelCount: 0, diagnosis: null }
      const finding = classifyMarketQuote({
        ...book, buyOrderCount: 0, twoSided: false,
        sides: {
          buy: { ...idle, orderCount: 0, state: 'blocked', reasonCodes: [reason] },
          sell: { ...idle, orderCount: 2, state: 'working', reasonCodes: [] },
        },
      }, null)
      expect(finding.kind).toBe('one_sided')
      expect(finding.doNot.join(' ')).toContain('Do not reset protective state')
    },
  )

  it.each(['waiting_for_mm_readiness', 'reconciling_orders'])(
    'preserves fresh liquidity warnings during %s but rejects mismatched snapshots', (phase) => {
      const inputs = makeBaseInputs()
      inputs.model.task = { runtime: { phase } } as OverviewModel['task']
      inputs.mandate.operationalStatus = 'UNKNOWN'
      const liquidityMarkets = [{
        ...book, buyOrderCount: 0, sellOrderCount: 0, twoSided: false, warningActive: true,
      }]
      expect(deriveTriageFinding({ ...inputs, liquidityMarkets }).severity).toBe('action')
      inputs.model.observation.liquiditySessionMismatch = true
      expect(deriveTriageFinding({ ...inputs, liquidityMarkets }).severity).toBe('watch')
    },
  )

  it.each([
    ['needs_attention', 'contact_support', 'escalate'],
    ['waiting', 'wait', 'watch'],
  ] as const)('honors %s even with orders on both sides', (state, next_action, severity) => {
    const inputs = makeBaseInputs()
    inputs.model.task = {
      operator: { state, next_action, label: 'Order verification', detail: 'Check orders.' },
    } as OverviewModel['task']
    const result = deriveTriageFinding({ ...inputs, liquidityMarkets: [book] })
    expect(result.severity).toBe(severity)
    expect(result.what).toContain('Order verification')
  })

  it('does not request manual recovery while the backend is handling shutdown', () => {
    const inputs = makeBaseInputs()
    inputs.mandate.operationalStatus = 'STOPPING'
    const result = deriveTriageFinding({
      ...inputs, liquidityMarkets: [],
      statusData: { recovery: { halted: true, next_action: 'wait' } } as components['schemas']['StatusResponseOutput'],
    })
    expect(result.severity).toBe('watch')
    expect(result.steps.join(' ')).not.toContain('Incident Recovery')
    expect(result.backendManagedRecovery).toBe(true)
  })

  it('returns normal severity only when all observed session markets are verified two-sided and healthy', () => {
    const { model, mandate, capital } = makeBaseInputs()
    const spotLiquidity = {
      market: 'spot',
      pair: 'BTC-USDT',
      twoSided: true,
      buyOrderCount: 3,
      sellOrderCount: 3,
      observation: 'fresh',
      observedAt: '2026-12-18T08:16:00Z',
    } as unknown as LiquidityMarketView
    const finding = deriveTriageFinding({
      statusData: null,
      model,
      mandate,
      liquidityMarkets: [spotLiquidity],
      capital,
      reconciliation: null,
    })
    expect(finding.severity).toBe('normal')
    expect(finding.what).toMatch(/two-sided/i)
  })

  it('does not report healthy when RUNNING session has no observed liquidity markets (P1 bug 2)', () => {
    const { model, mandate, capital } = makeBaseInputs()
    const finding = deriveTriageFinding({
      statusData: null,
      model,
      mandate,
      liquidityMarkets: [],
      capital,
      reconciliation: null,
    })
    expect(finding.severity).toBe('watch')
    expect(finding.what).not.toMatch(/healthy/i)
    expect(finding.what).toMatch(/unverified|missing/i)
  })

  it('does not escalate to action on transient 0/3 pending BUY refresh (P1 bug 1)', () => {
    const { model, mandate, capital } = makeBaseInputs()
    const snapshots = [
      { buy: 3, sell: 3, ts: '2026-12-18T08:16:00Z', pending: false },
      { buy: 0, sell: 3, ts: '2026-12-18T08:16:02Z', pending: true },
      { buy: 3, sell: 3, ts: '2026-12-18T08:16:04Z', pending: false },
      { buy: 3, sell: 3, ts: '2026-12-18T08:16:06Z', pending: false },
    ]
    const severities = snapshots.map((s) =>
      deriveTriageFinding({
        statusData: null,
        model,
        mandate,
        liquidityMarkets: [
          {
            market: 'spot',
            pair: 'LIFE-USDT',
            twoSided: s.buy > 0 && s.sell > 0,
            buyOrderCount: s.buy,
            sellOrderCount: s.sell,
            observation: 'fresh',
            observedAt: s.ts,
            activitySource: 'liquidity',
            activityObservedAt: s.ts,
            warningActive: false,
            warningAfterSeconds: 20,
            sides: {
              buy: {
                orderCount: s.buy,
                state: s.pending ? 'pending' : 'working',
                pending: s.pending,
                pendingCreateCount: s.pending ? 1 : 0,
                pendingCancelCount: 0,
                reasonCodes: s.pending ? ['proposal_pending_confirmation'] : [],
                diagnosis: s.pending
                  ? {
                      stage: 'submission_pending',
                      source: 'order_tracker',
                      observed_seconds: 2,
                      next_action: 'Wait for order confirmation. A pending order may still be waiting to be sent.',
                      error_type: null,
                    }
                  : null,
              },
              sell: {
                orderCount: s.sell,
                state: 'working',
                pending: false,
                pendingCreateCount: 0,
                pendingCancelCount: 0,
                reasonCodes: [],
                diagnosis: null,
              },
            },
          } as unknown as LiquidityMarketView,
        ],
        capital,
        reconciliation: null,
      }).severity,
    )
    expect(severities).toEqual(['normal', 'watch', 'normal', 'normal'])
    expect(severities.filter((sev) => sev === 'action')).toHaveLength(0)
  })

  it('escalates one-sided wait from watch to action at exact warning_after_seconds and resets on stage change', () => {
    const { model, mandate, capital } = makeBaseInputs()
    const makeMarket = (observedSeconds: number, stage: 'submission_pending' | 'cancel_confirmation') =>
      ({
        market: 'spot',
        pair: 'LIFE-USDT',
        twoSided: false,
        buyOrderCount: 0,
        sellOrderCount: 3,
        observation: 'fresh',
        observedAt: '2026-12-18T08:16:20Z',
        activitySource: 'liquidity',
        activityObservedAt: '2026-12-18T08:16:20Z',
        warningActive: false,
        warningAfterSeconds: 20,
        sides: {
          buy: {
            orderCount: 0,
            state: 'pending',
            pending: true,
            pendingCreateCount: stage === 'submission_pending' ? 1 : 0,
            pendingCancelCount: stage === 'cancel_confirmation' ? 1 : 0,
            reasonCodes: ['proposal_pending_confirmation'],
            diagnosis: {
              stage,
              source: 'order_tracker',
              observed_seconds: observedSeconds,
              next_action: observedSeconds >= 20
                ? 'Contact support with service incidents and order details; this observed wait exceeded the warning interval.'
                : 'Wait for order confirmation. A pending order may still be waiting to be sent.',
              error_type: null,
            },
          },
          sell: {
            orderCount: 3,
            state: 'working',
            pending: false,
            pendingCreateCount: 0,
            pendingCancelCount: 0,
            reasonCodes: [],
            diagnosis: null,
          },
        },
      }) as unknown as LiquidityMarketView

    const at19s = deriveTriageFinding({
      statusData: null,
      model,
      mandate,
      liquidityMarkets: [makeMarket(19, 'submission_pending')],
      capital,
      reconciliation: null,
    })
    expect(at19s.severity).toBe('watch')
    expect(at19s.what).toContain('19s')

    const at20s = deriveTriageFinding({
      statusData: null,
      model,
      mandate,
      liquidityMarkets: [makeMarket(20, 'submission_pending')],
      capital,
      reconciliation: null,
    })
    expect(at20s.severity).toBe('action')
    expect(at20s.steps.join(' ')).toContain('Contact support with service incidents and order details')

    const stageChanged = deriveTriageFinding({
      statusData: null,
      model,
      mandate,
      liquidityMarkets: [makeMarket(0, 'cancel_confirmation')],
      capital,
      reconciliation: null,
    })
    expect(stageChanged.severity).toBe('watch')
    expect(stageChanged.what).toContain('0s')
  })

  it('tracks missing side accurately when switching from SELL-missing to BUY-missing', () => {
    const { model, mandate, capital } = makeBaseInputs()
    const sellMissing = deriveTriageFinding({
      statusData: null,
      model,
      mandate,
      liquidityMarkets: [
        {
          market: 'spot',
          pair: 'LIFE-USDT',
          twoSided: false,
          buyOrderCount: 3,
          sellOrderCount: 0,
          observation: 'fresh',
          observedAt: '2026-12-18T08:16:10Z',
          activitySource: 'liquidity',
          activityObservedAt: '2026-12-18T08:16:10Z',
          warningActive: false,
          warningAfterSeconds: 20,
          sides: {
            buy: { orderCount: 3, state: 'working', pending: false, pendingCreateCount: 0, pendingCancelCount: 0, reasonCodes: [], diagnosis: null },
            sell: {
              orderCount: 0,
              state: 'pending',
              pending: true,
              pendingCreateCount: 1,
              pendingCancelCount: 0,
              reasonCodes: ['proposal_pending_confirmation'],
              diagnosis: { skew_sizing: null, stage: 'submission_pending', source: 'order_tracker', observed_seconds: 15, next_action: 'Wait for order confirmation.', error_type: null },
            },
          },
        } as unknown as LiquidityMarketView,
      ],
      capital,
      reconciliation: null,
    })
    expect(sellMissing.severity).toBe('watch')
    expect(sellMissing.what).toContain('BUY only')
    expect(sellMissing.what).toContain('SELL')
    expect(sellMissing.what).toContain('15s')

    const buyMissing = deriveTriageFinding({
      statusData: null,
      model,
      mandate,
      liquidityMarkets: [
        {
          market: 'spot',
          pair: 'LIFE-USDT',
          twoSided: false,
          buyOrderCount: 0,
          sellOrderCount: 3,
          observation: 'fresh',
          observedAt: '2026-12-18T08:16:12Z',
          activitySource: 'liquidity',
          activityObservedAt: '2026-12-18T08:16:12Z',
          warningActive: false,
          warningAfterSeconds: 20,
          sides: {
            buy: {
              orderCount: 0,
              state: 'pending',
              pending: true,
              pendingCreateCount: 1,
              pendingCancelCount: 0,
              reasonCodes: ['proposal_pending_confirmation'],
              diagnosis: { skew_sizing: null, stage: 'submission_pending', source: 'order_tracker', observed_seconds: 2, next_action: 'Wait for order confirmation.', error_type: null },
            },
            sell: { orderCount: 3, state: 'working', pending: false, pendingCreateCount: 0, pendingCancelCount: 0, reasonCodes: [], diagnosis: null },
          },
        } as unknown as LiquidityMarketView,
      ],
      capital,
      reconciliation: null,
    })
    expect(buyMissing.severity).toBe('watch')
    expect(buyMissing.what).toContain('SELL only')
    expect(buyMissing.what).toContain('BUY')
    expect(buyMissing.what).toContain('2s')
    expect(buyMissing.what).not.toContain('15s')
  })

  it('handles 0/0 active quotes via warning_active flag without hardcoded timer fallback', () => {
    const { model, mandate, capital } = makeBaseInputs()
    const baseMarket = {
      market: 'spot',
      pair: 'LIFE-USDT',
      twoSided: false,
      buyOrderCount: 0,
      sellOrderCount: 0,
      observation: 'fresh',
      observedAt: '2026-12-18T08:16:30Z',
      activitySource: 'liquidity',
      activityObservedAt: '2026-12-18T08:16:30Z',
      why: { elapsedSeconds: 300, eligibleSeconds: 300, notEligibleSeconds: 0, unknownSeconds: 0, quotingAbsentSeconds: 150, diagnosis: null },
    }

    const warningFalse = deriveTriageFinding({
      statusData: null,
      model,
      mandate,
      liquidityMarkets: [{ ...baseMarket, warningActive: false, warningAfterSeconds: 0 } as unknown as LiquidityMarketView],
      capital,
      reconciliation: null,
    })
    expect(warningFalse.severity).toBe('watch')
    expect(warningFalse.what).toMatch(/no active quotes/i)
    expect(warningFalse.what).not.toMatch(/healthy|stopped/i)

    const warningTrue = deriveTriageFinding({
      statusData: null,
      model,
      mandate,
      liquidityMarkets: [{ ...baseMarket, warningActive: true, warningAfterSeconds: 20 } as unknown as LiquidityMarketView],
      capital,
      reconciliation: null,
    })
    expect(warningTrue.severity).toBe('action')
    expect(warningTrue.what).toMatch(/no active quotes/i)
  })

  it('reports Spot Outflow policy at watch, then elevates to action when both sides are lost with warning_active', () => {
    const { model, mandate, capital } = makeBaseInputs()
    model.risk.spotOutflow = {
      ready: true,
      stale: false,
      buy_allowed: false,
      recorded_net_outflow_quote: '490.00',
      reserved_quote: '10.00',
      reason_code: 'spot_outflow_buy_blocked',
      policy: { max_net_outflow_quote: '500.00', window_seconds: 3600 },
    } as unknown as OverviewModel['risk']['spotOutflow']

    const buyBlockedOnly = deriveTriageFinding({
      statusData: null,
      model,
      mandate,
      liquidityMarkets: [
        {
          market: 'spot',
          pair: 'LIFE-USDT',
          twoSided: false,
          buyOrderCount: 0,
          sellOrderCount: 3,
          observation: 'fresh',
          observedAt: '2026-12-18T08:16:00Z',
          activitySource: 'liquidity',
          activityObservedAt: '2026-12-18T08:16:00Z',
          warningActive: false,
          warningAfterSeconds: 20,
          sides: {
            buy: {
              orderCount: 0,
              state: 'blocked',
              pending: false,
              pendingCreateCount: 0,
              pendingCancelCount: 0,
              reasonCodes: ['spot_outflow_limit'],
              diagnosis: {
                skew_sizing: null,
                stage: 'trading_conditions',
                source: 'controller_observation',
                observed_seconds: 45,
                next_action: 'Review exposure and configured limits; do not reset protective state to bypass them.',
                error_type: null,
              },
            },
            sell: { orderCount: 3, state: 'working', pending: false, pendingCreateCount: 0, pendingCancelCount: 0, reasonCodes: [], diagnosis: null },
          },
        } as unknown as LiquidityMarketView,
      ],
      capital,
      reconciliation: null,
    })
    expect(buyBlockedOnly.severity).toBe('watch')
    expect(buyBlockedOnly.what).toContain('Spot Outflow')
    expect(buyBlockedOnly.steps.join(' ')).not.toMatch(/increase.*limit|raise.*limit/i)
    expect(buyBlockedOnly.doNot.join(' ')).toMatch(/do not reset|avoid stopping/i)

    const bothLostWithWarning = deriveTriageFinding({
      statusData: null,
      model,
      mandate,
      liquidityMarkets: [
        {
          market: 'spot',
          pair: 'LIFE-USDT',
          twoSided: false,
          buyOrderCount: 0,
          sellOrderCount: 0,
          observation: 'fresh',
          observedAt: '2026-12-18T08:16:30Z',
          activitySource: 'liquidity',
          activityObservedAt: '2026-12-18T08:16:30Z',
          warningActive: true,
          warningAfterSeconds: 20,
          why: { elapsedSeconds: 300, eligibleSeconds: 300, notEligibleSeconds: 0, unknownSeconds: 0, quotingAbsentSeconds: 25, diagnosis: null },
        } as unknown as LiquidityMarketView,
      ],
      capital,
      reconciliation: null,
    })
    expect(bothLostWithWarning.severity).toBe('action')
    expect(bothLostWithWarning.what).toContain('Spot Outflow')
    expect(bothLostWithWarning.what).toMatch(/no active quotes/i)
  })

  it('shows separate status and liquidity timestamps when status Quote Guard is blocked before newer two-sided liquidity', () => {
    const { model, mandate, capital } = makeBaseInputs()
    model.observation = {
      ...model.observation,
      status: 'fresh',
      observedAt: '2026-12-18T10:00:00Z',
      liquidityObservedAt: '2026-12-18T10:00:04Z',
    } as OverviewModel['observation']

    const statusData = {
      observation: { observed_at: '2026-12-18T10:00:00Z', stale: false, session_matches: true, reason_code: null },
      markets: [
        {
          market: 'spot',
          pair: 'LIFE-USDT',
          quote_guard: {
            ready: false,
            deviation_bps: '25.0',
            mode: 'strict',
            reason_code: 'guard_blocked',
            evaluated_at: '2026-12-18T10:00:00Z',
          },
        },
      ],
    } as unknown as components['schemas']['StatusResponseOutput']

    const finding = deriveTriageFinding({
      statusData,
      model,
      mandate,
      liquidityMarkets: [
        {
          market: 'spot',
          pair: 'LIFE-USDT',
          twoSided: true,
          buyOrderCount: 3,
          sellOrderCount: 3,
          observation: 'fresh',
          observedAt: '2026-12-18T10:00:04Z',
        } as unknown as LiquidityMarketView,
      ],
      capital,
      reconciliation: null,
    })
    expect(finding.severity).toBe('watch')
    expect(finding.what).toContain('guard_blocked')
    expect(finding.what).not.toMatch(/recovering/i)
    expect(finding.what).toContain('10:00:00')
    expect(finding.what).toContain('10:00:04')
  })

  it('watches missing Perp in both-mode, does not require Perp quotes in Spot-only mode, and preserves stale Perp exposure alerts', () => {
    const { model, mandate, capital } = makeBaseInputs()
    const spotTwoSided = {
      market: 'spot',
      pair: 'LIFE-USDT',
      twoSided: true,
      buyOrderCount: 3,
      sellOrderCount: 3,
      observation: 'fresh',
      observedAt: '2026-12-18T08:16:00Z',
    } as unknown as LiquidityMarketView

    const bothModeMissingPerp = deriveTriageFinding({
      statusData: null,
      model,
      mandate: { ...mandate, activeMarketMode: 'both', marketMode: 'Spot + Perp' },
      liquidityMarkets: [spotTwoSided],
      capital,
      reconciliation: null,
    })
    expect(bothModeMissingPerp.severity).toBe('watch')
    expect(bothModeMissingPerp.what).toMatch(/perp/i)
    expect(bothModeMissingPerp.what).toMatch(/unverified|missing/i)

    const spotOnlyHealthy = deriveTriageFinding({
      statusData: null,
      model,
      mandate: { ...mandate, activeMarketMode: 'spot', marketMode: 'Spot' },
      liquidityMarkets: [spotTwoSided],
      capital,
      reconciliation: null,
    })
    expect(spotOnlyHealthy.severity).toBe('normal')

    const spotOnlyWithStalePerpPosition = deriveTriageFinding({
      statusData: null,
      model,
      mandate: { ...mandate, activeMarketMode: 'spot', marketMode: 'Spot' },
      liquidityMarkets: [spotTwoSided],
      capital: {
        ...capital,
        positions: [
          {
            market: 'perpetual',
            pair: 'LIFE-USDT',
            side: 'LONG',
            amount: '10',
            entry: '1.0',
            pnlUsdt: '-0.5',
            marginUsdt: null,
            liqPrice: null,
            inventoryLimit: null,
            stale: true,
            observedAt: '2026-12-18T08:10:00Z',
          },
        ],
      },
      reconciliation: null,
    })
    expect(spotOnlyWithStalePerpPosition.severity).toBe('watch')
    expect(spotOnlyWithStalePerpPosition.what).toContain('STALE')
  })

  it('never calls STOPPED, STARTING, STOPPING, stale, or session_mismatch healthy', () => {
    const { model, mandate, capital } = makeBaseInputs()
    const stopped = deriveTriageFinding({
      statusData: null,
      model,
      mandate: { ...mandate, operationalStatus: 'STOPPED', activeMarketMode: undefined },
      liquidityMarkets: [],
      capital,
      reconciliation: null,
    })
    expect(stopped.severity).toBe('normal')
    expect(stopped.what).not.toMatch(/healthy/i)
    expect(stopped.what).toMatch(/stopped|no market-making session/i)

    const starting = deriveTriageFinding({
      statusData: null,
      model,
      mandate: { ...mandate, operationalStatus: 'STARTING', activeMarketMode: undefined },
      liquidityMarkets: [],
      capital,
      reconciliation: null,
    })
    expect(starting.severity).toBe('watch')
    expect(starting.what).not.toMatch(/healthy/i)

    const stale = deriveTriageFinding({
      statusData: null,
      model: { ...model, observation: { ...model.observation, status: 'stale', observedAt: '2026-12-18T08:00:00Z' } } as OverviewModel,
      mandate: { ...mandate, operationalStatus: 'STALE' },
      liquidityMarkets: [],
      capital,
      reconciliation: null,
    })
    expect(stale.severity).toBe('watch')
    expect(stale.what).toMatch(/stale|unverified/i)
  })

  it('escalates immediately on HALT or drawdown breach regardless of quoting state', () => {
    const { model, mandate, capital } = makeBaseInputs()
    const halted = deriveTriageFinding({
      statusData: {
        recovery: {
          halted: true,
          detail: 'Unresolved orders detected',
          cause: { current_reason_code: 'unresolved_orders' },
        },
      } as unknown as components['schemas']['StatusResponseOutput'],
      model,
      mandate,
      liquidityMarkets: [],
      capital,
      reconciliation: null,
    })
    expect(halted.severity).toBe('escalate')
    expect(halted.what).toContain('unresolved_orders')

    model.risk.drawdown = {
      ready: false,
      operator_action_required: true,
      stale: false,
      breached_controller_id: null,
      reason_code: 'drawdown_global_limit',
      global_drawdown_quote: '55.00',
      max_global_drawdown_quote: '50.00',
    } as unknown as OverviewModel['risk']['drawdown']
    const drawdown = deriveTriageFinding({
      statusData: null,
      model,
      mandate,
      liquidityMarkets: [],
      capital,
      reconciliation: null,
    })
    expect(drawdown.severity).toBe('escalate')
    expect(drawdown.what).toContain('Drawdown protection triggered')

    model.risk.drawdown = {
      ...model.risk.drawdown!,
      reason_code: 'drawdown_controller_limit',
      breached_controller_id: 'spot-1',
    }
    const controller = deriveTriageFinding({ model, mandate, capital, liquidityMarkets: [book] })
    expect(controller.severity).toBe('escalate')
    expect(controller.what).toContain('Controller spot-1')
    expect(controller.what).not.toContain('55.00')
  })

  it('keeps severity normal when prices and spreads change continuously while two-sided quoting is valid', () => {
    const { model, mandate, capital } = makeBaseInputs()
    const samples = [
      { bestBid: '0.04510', bestAsk: '0.04530', spreadActualBps: 44.3, ts: '2026-12-18T08:16:00Z' },
      { bestBid: '0.04550', bestAsk: '0.04590', spreadActualBps: 87.5, ts: '2026-12-18T08:16:02Z' },
      { bestBid: '0.04480', bestAsk: '0.04510', spreadActualBps: 66.7, ts: '2026-12-18T08:16:04Z' },
    ]
    const severities = samples.map((s) =>
      deriveTriageFinding({
        statusData: null,
        model,
        mandate,
        liquidityMarkets: [
          {
            market: 'spot',
            pair: 'LIFE-USDT',
            twoSided: true,
            buyOrderCount: 3,
            sellOrderCount: 3,
            bestBid: s.bestBid,
            bestAsk: s.bestAsk,
            spreadActualBps: s.spreadActualBps,
            observation: 'fresh',
            observedAt: s.ts,
          } as unknown as LiquidityMarketView,
        ],
        capital,
        reconciliation: null,
      }).severity,
    )
    expect(severities).toEqual(['normal', 'normal', 'normal'])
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

    expect(finding.severity).toBe('watch')
    expect(finding.what).toContain('Spot Outflow is blocking new Spot BUY orders')
    expect(finding.what).toContain('reserved')
    expect(finding.what).not.toContain('causing')
    expect(finding.what).not.toContain('pulling')
    expect(finding.impact).not.toContain('SELL orders continue working')
    expect(finding.what).toContain('rolling 1 hour window')
    if (side) expect(finding.what).toContain(`ONE-SIDED (${side} only`)
    else expect(finding.what).not.toContain('ONE-SIDED')
    expect(finding.what).toContain('42.1%')
    expect(finding.what).toContain('Quote Guard is recovering')
    expect(finding.what).toContain('Exchange Reconciliation is unavailable (9d 0h ago)')
    expect(finding.what).toContain('Retained Perpetual position data is STALE')
    expect(finding.doNot.join(' ')).toContain('stop the session')
    expect(finding.blockers.length).toBeGreaterThanOrEqual(2)
  })
})

describe('applyQuoteRecoveryConfirmation (P2)', () => {
  it('transitions Normal -> Watch -> Watch (Quotes restored · verifying) -> Normal on two fresh two-sided samples', () => {
    const { model, mandate, capital } = makeBaseInputs()
    const makeSpot = (buy: number, sell: number, ts: string) =>
      ({
        market: 'spot',
        pair: 'LIFE-USDT',
        twoSided: buy > 0 && sell > 0,
        buyOrderCount: buy,
        sellOrderCount: sell,
        observation: 'fresh',
        observedAt: ts,
        activitySource: 'liquidity',
        activityObservedAt: ts,
        warningActive: false,
        warningAfterSeconds: 20,
      }) as unknown as LiquidityMarketView

    const sequence = [
      { buy: 3, sell: 3, ts: '2026-12-18T08:16:00Z' },
      { buy: 0, sell: 3, ts: '2026-12-18T08:16:02Z' },
      { buy: 3, sell: 3, ts: '2026-12-18T08:16:04Z' },
      { buy: 3, sell: 3, ts: '2026-12-18T08:16:06Z' },
    ]

    let state = createQuoteRecoveryState()
    const results = sequence.map((s) => {
      const raw = deriveTriageFinding({
        statusData: null,
        model,
        mandate,
        liquidityMarkets: [makeSpot(s.buy, s.sell, s.ts)],
        capital,
        reconciliation: null,
      })
      const step = applyQuoteRecoveryConfirmation(state, raw, {
        botId: 'bot-1',
        ownerId: 'owner-1',
        sessionId: 'session-1',
        generation: 1,
        marketsKey: 'spot:LIFE-USDT',
        observedAt: s.ts,
      })
      state = step.state
      return step.finding
    })

    expect(results.map((r) => r.severity)).toEqual(['normal', 'watch', 'watch', 'normal'])
    expect(results[2].what).toContain('Quotes restored · verifying')
  })

  it('does not confirm recovery on duplicate or late timestamps and escalates immediately on HALT', () => {
    const { model, mandate, capital } = makeBaseInputs()
    const meta = (ts: string) => ({
      botId: 'bot-1',
      ownerId: 'owner-1',
      sessionId: 'session-1',
      generation: 1,
      marketsKey: 'spot:LIFE-USDT',
      observedAt: ts,
    })

    const deficit = deriveTriageFinding({
      statusData: null,
      model,
      mandate,
      liquidityMarkets: [
        {
          market: 'spot',
          pair: 'LIFE-USDT',
          twoSided: false,
          buyOrderCount: 0,
          sellOrderCount: 3,
          observation: 'fresh',
          observedAt: '2026-12-18T08:16:02Z',
        } as unknown as LiquidityMarketView,
      ],
      capital,
      reconciliation: null,
    })
    const twoSided = (ts: string) =>
      deriveTriageFinding({
        statusData: null,
        model,
        mandate,
        liquidityMarkets: [
          {
            market: 'spot',
            pair: 'LIFE-USDT',
            twoSided: true,
            buyOrderCount: 3,
            sellOrderCount: 3,
            observation: 'fresh',
            observedAt: ts,
          } as unknown as LiquidityMarketView,
        ],
        capital,
        reconciliation: null,
      })

    let state = createQuoteRecoveryState()
    state = applyQuoteRecoveryConfirmation(state, deficit, meta('2026-12-18T08:16:02Z')).state

    for (const ts of ['2026-12-18T08:16:00Z', '2026-12-18T08:16:01Z', '2026-12-18T08:16:02Z']) {
      const late = applyQuoteRecoveryConfirmation(state, twoSided(ts), meta(ts))
      expect(late.state).toEqual(state)
      expect(late.finding.severity).toBe('watch')
      expect(late.finding.what).not.toContain('restored')
    }

    // 1st two-sided sample enters verifying
    const first = applyQuoteRecoveryConfirmation(state, twoSided('2026-12-18T08:16:04Z'), meta('2026-12-18T08:16:04Z'))
    state = first.state
    expect(first.finding.severity).toBe('watch')
    expect(first.finding.what).toContain('Quotes restored · verifying')

    // Duplicate timestamp must NOT confirm recovery
    const duplicate = applyQuoteRecoveryConfirmation(state, twoSided('2026-12-18T08:16:04Z'), meta('2026-12-18T08:16:04Z'))
    state = duplicate.state
    expect(duplicate.finding.severity).toBe('watch')

    // Late/older timestamp must NOT confirm recovery
    const late = applyQuoteRecoveryConfirmation(state, twoSided('2026-12-18T08:16:03Z'), meta('2026-12-18T08:16:03Z'))
    state = late.state
    expect(late.finding.severity).toBe('watch')

    // HALT arriving mid-verification MUST escalate immediately
    const haltRaw = deriveTriageFinding({
      statusData: {
        recovery: {
          halted: true,
          detail: 'Emergency halt',
          cause: { current_reason_code: 'unresolved_orders' },
        },
      } as unknown as components['schemas']['StatusResponseOutput'],
      model,
      mandate,
      liquidityMarkets: [],
      capital,
      reconciliation: null,
    })
    const halted = applyQuoteRecoveryConfirmation(state, haltRaw, meta('2026-12-18T08:16:06Z'))
    expect(halted.finding.severity).toBe('escalate')
  })
})
