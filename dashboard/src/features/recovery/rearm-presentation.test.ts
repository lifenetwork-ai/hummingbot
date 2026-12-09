import { describe, expect, it } from 'vitest'
import { drawdownRearmCheckReceipt, drawdownRearmConfirmReceipt } from '../../test/mocks/receiptFixtures'
import type { RearmOperation } from './rearm'
import { deriveDrawdownValuation } from './rearm-presentation'

const checkReceipt = drawdownRearmCheckReceipt as RearmOperation

describe('drawdown valuation presentation', () => {
  it('presents the server-valued drawdown metrics from a reviewable check receipt', () => {
    const valuation = deriveDrawdownValuation(checkReceipt)!
    expect(valuation.scope).toBe('verified_checkpoint')
    expect(valuation.verifiedCheckpoint).toBe(true)
    expect(valuation.global).toEqual({ pnl: '-15.5', peak: '12', drawdown: '27.5', limit: '60', withinLimit: true })
    expect(valuation.controllers).toEqual([
      { id: 'BTC-USDT', metric: { pnl: '-15.5', peak: '10', drawdown: '25.5', limit: '50', withinLimit: true } },
    ])
    expect(valuation.marks).toEqual([{ id: 'BTC-USDT', midPrice: '63000.5' }])
    expect(valuation.withinLimits).toBe(true)
  })

  it('shows no valuation without a drawdown payload and survives malformed data', () => {
    expect(deriveDrawdownValuation(undefined)).toBeNull()
    expect(deriveDrawdownValuation(drawdownRearmConfirmReceipt as RearmOperation)).toBeNull()
    expect(deriveDrawdownValuation({ ...checkReceipt, verification: { drawdown: { controllers: 'bad' } } } as RearmOperation)?.controllers).toEqual([])
    const { verification: _absent, ...withoutVerification } = checkReceipt
    expect(deriveDrawdownValuation(withoutVerification as RearmOperation)).toBeNull()
  })

  it('reports the reviewed drawdown stop carried by the receipt', () => {
    const valuation = deriveDrawdownValuation(checkReceipt)!
    expect(valuation.haltCause).toBe('drawdown_global_limit')
    expect(deriveDrawdownValuation({ ...checkReceipt, verification: { drawdown: {}, halt_cause: { reason_code: 'drawdown_controller_limit' } } } as RearmOperation)?.haltCause).toBe('drawdown_controller_limit')
    expect(deriveDrawdownValuation({ ...checkReceipt, verification: { drawdown: {} } } as RearmOperation)?.haltCause).toBeNull()
  })
})
