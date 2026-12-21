import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import type { OverviewModel } from './model'
import type { CapitalRiskView, LiquidityMarketView, MandateView } from './supplement'
import { TriageActionCenter } from './TriageActionCenter'

vi.mock('@tanstack/react-router', () => ({
  Link: ({ children, to, className }: { children: React.ReactNode; to?: string; className?: string }) => (
    <a href={to ?? '#'} className={className}>
      {children}
    </a>
  ),
}))

function makeProps(buyOrderCount: number, sellOrderCount: number, ts: string) {
  const model = {
    observation: {
      status: 'fresh',
      observedAt: ts,
      liquidityObservedAt: ts,
    },
    risk: {
      drawdown: null,
      spotOutflow: null,
    },
    accounts: [],
  } as unknown as OverviewModel

  const mandate = {
    profileId: 'sideways',
    selection: 'fixed',
    randomStep: null,
    marketMode: 'Spot',
    activeMarketMode: 'spot',
    durationMode: 'until_stopped',
    timeRemainingSeconds: null,
    totalSessionSeconds: null,
    running: true,
    operationalStatus: 'RUNNING',
    observedAt: ts,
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

  const liquidityMarkets: LiquidityMarketView[] = [
    {
      market: 'spot',
      pair: 'LIFE-USDT',
      twoSided: buyOrderCount > 0 && sellOrderCount > 0,
      buyOrderCount,
      sellOrderCount,
      observation: 'fresh',
      observedAt: ts,
      activitySource: 'liquidity',
      activityObservedAt: ts,
      warningActive: false,
      warningAfterSeconds: 20,
      spreadActualBps: 4.5,
      spreadTargetBps: 8,
      bestBid: '0.0450',
      bestAsk: '0.0452',
      bidNotional: '100',
      askNotional: '100',
      coverageFraction: null,
      totalTimeCoverageFraction: null,
      coverageTargetFraction: null,
      rollingCoverageAvailable: false,
      measurementReady: false,
      eligibleSeconds: 60,
      restrictedSeconds: 0,
      eligibilityUnknownSeconds: 0,
      measurementReason: null,
      fullWindow: false,
      why: {
        elapsedSeconds: 60,
        eligibleSeconds: 60,
        notEligibleSeconds: 0,
        unknownSeconds: 0,
        quotingAbsentSeconds: null,
        diagnosis: null,
      },
      depth: { available: false, reason: null },
      slippage: { available: false, reason: null },
    },
  ]

  return { model, mandate, capital, liquidityMarkets }
}

describe('TriageActionCenter', () => {
  it('keeps the details drawer open when a poll transitions severity from Watch to Normal', () => {
    const watchProps = makeProps(0, 3, '2026-12-18T08:16:02Z')
    const { rerender } = render(
      <TriageActionCenter
        {...watchProps}
        statusData={null}
        onOpenRiskGuards={vi.fn()}
      />,
    )

    expect(screen.getByText(/Watch/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /View details/i }))
    expect(screen.getByRole('dialog', { name: /Situation Summary/i })).toBeInTheDocument()

    // Poll arrives with restored two-sided quotes (Normal)
    const normalProps = makeProps(3, 3, '2026-12-18T08:16:04Z')
    rerender(
      <TriageActionCenter
        {...normalProps}
        statusData={null}
        onOpenRiskGuards={vi.fn()}
      />,
    )

    // Drawer must remain open and reflect the updated Normal state
    expect(screen.getByRole('dialog', { name: /Situation Summary/i })).toBeInTheDocument()
    expect(screen.getAllByText(/Two-sided quoting is active/i).length).toBeGreaterThanOrEqual(1)
  })

  it('does not steal keyboard focus from another element on poll updates', () => {
    const normalProps = makeProps(3, 3, '2026-12-18T08:16:00Z')
    const { rerender } = render(
      <div>
        <button type="button">External Focus Target</button>
        <TriageActionCenter
          {...normalProps}
          statusData={null}
          onOpenRiskGuards={vi.fn()}
        />
      </div>,
    )

    const externalBtn = screen.getByRole('button', { name: 'External Focus Target' })
    externalBtn.focus()
    expect(externalBtn).toHaveFocus()

    const watchProps = makeProps(0, 3, '2026-12-18T08:16:02Z')
    rerender(
      <div>
        <button type="button">External Focus Target</button>
        <TriageActionCenter
          {...watchProps}
          statusData={null}
          onOpenRiskGuards={vi.fn()}
        />
      </div>,
    )

    expect(externalBtn).toHaveFocus()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })
})
