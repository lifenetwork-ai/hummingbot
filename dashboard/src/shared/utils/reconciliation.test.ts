import { describe, expect, it } from 'vitest'
import type { components } from '../../core/api/schema'
import { reconciliationReceipt } from '../../test/mocks/receiptFixtures'
import { summarizeReconciliation } from './reconciliation'

type Receipt = components['schemas']['ReconciliationReceiptOutput']
function result(state: Receipt['report']['state'], sessionId: string | null = 'old') {
  const report = { ...reconciliationReceipt.report, state, finished_at: null, markets: [] }
  return { check: { ...reconciliationReceipt, session_id: sessionId, report }, report }
}

describe('reconciliation session attribution', () => {
  it.each(['matched', 'unavailable', 'incomplete'] as const)('keeps a previous %s out of current health', (state) => {
    expect(summarizeReconciliation(result(state), 'new')).toMatchObject({
      state: 'not_checked', previousState: state, needsAttention: false, finishedAt: null, isOverdue: false,
    })
  })

  it.each([['new', 'new'], [null, 'new'], ['old', null]])('preserves warnings when session is current or unknown', (requested, current) => {
    expect(summarizeReconciliation(result('unavailable', requested), current))
      .toMatchObject({ state: 'unavailable', needsAttention: true })
  })

  it.each(['mismatch', 'incomplete'] as const)('retains actual differences from an earlier %s report', (state) => {
    const report = { ...reconciliationReceipt.report, state }
    const check = { ...reconciliationReceipt, session_id: 'old', report }
    expect(summarizeReconciliation({ check, report }, 'new')).toMatchObject({
      state: 'mismatch', previousState: state, needsAttention: true, reasons: ['exchange_order_missing_locally'],
    })
  })

  it('never retires an in-flight request', () => {
    const { check, report } = result('checking')
    expect(summarizeReconciliation({ check: { ...check, status: 'applying' }, report }, 'new').state).toBe('checking')
  })
})
