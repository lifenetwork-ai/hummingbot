import { describe, expect, it } from 'vitest'
import { buildIncidentBundle } from './incidentBundle'

describe('buildIncidentBundle', () => {
  it('formats a complete standardized Markdown incident bundle', () => {
    const bundle = buildIncidentBundle({
      generatedAt: new Date('2026-12-18T08:16:00Z'),
      pageUrl: 'http://localhost:3000/',
      screenContext: 'Overview Action Center',
      botId: 'hummingbot-demo',
      environment: 'demo',
      exchangeAccountId: '900428527479354593',
      sessionId: '7d74ca60-c',
      profileId: 'sideways',
      marketMode: 'Spot',
      controlVersion: 242,
      operationalStatus: 'RUNNING',
      blockers: [
        {
          label: 'Spot Outflow',
          detail: '506.30 USDT / 500.00 USDT over the rolling 1 hour window',
          technicalCode: 'spot_outflow_buy_blocked',
        },
      ],
      reconciliation: {
        state: 'unavailable',
        finishedAt: '2026-12-09T12:27:43Z',
        reasons: ['authenticated_connector_unavailable'],
      },
      staleSignals: ['Perp position BTC-USDT LONG 0.087 is STALE'],
      operatorNote: 'Please confirm whether Spot Outflow limit should be raised in Managed YAML.',
    })

    expect(bundle).toContain('### LifeAI Market Making — Incident Bundle')
    expect(bundle).toContain('2026-12-18T08:16:00.000Z')
    expect(bundle).toContain('hummingbot-demo · demo · 900428527479354593')
    expect(bundle).toContain('7d74ca60-c · sideways · Spot')
    expect(bundle).toContain('v242 · RUNNING')
    expect(bundle).toContain('Spot Outflow: 506.30 USDT / 500.00 USDT')
    expect(bundle).toContain('`spot_outflow_buy_blocked`')
    expect(bundle).toContain('`unavailable`')
    expect(bundle).toContain('`authenticated_connector_unavailable`')
    expect(bundle).toContain('Perp position BTC-USDT LONG 0.087 is STALE')
    expect(bundle).toContain('Managed YAML')
  })
})
