import { act, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { completionOverview } from '../../test/mocks/completionFixtures'
import { CurrentOperation } from './CurrentOperation'

describe('CurrentOperation freshness pill', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-12-18T09:00:00.000Z'))
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('shows only Live within 5s and under slight future clock skew while preserving exact time in tooltip', () => {
    const { rerender } = render(
      <CurrentOperation
        status="RUNNING"
        markets={[]}
        observedAt="2026-12-18T09:00:02.000Z"
        statusObservation="fresh"
        onQuoteDetails={vi.fn()}
        onRefresh={vi.fn()}
      />,
    )

    const pill = screen.getByRole('button', { name: /Refresh overview data$/ })
    expect(pill).toHaveTextContent('Live')
    expect(pill.textContent).not.toMatch(/ago|\d{2}:\d{2}:\d{2}/)
    expect(pill.getAttribute('title')).toMatch(/^Latest observation at \d{2}:\d{2}:\d{2} · Click to refresh now$/)

    // Fresh observation 4s old still stays quiet as "Live"
    rerender(
      <CurrentOperation
        status="RUNNING"
        markets={[]}
        observedAt="2026-12-18T08:59:56.000Z"
        statusObservation="fresh"
        onQuoteDetails={vi.fn()}
        onRefresh={vi.fn()}
      />,
    )
    expect(pill).toHaveTextContent('Live')
    expect(pill.textContent).not.toContain('ago')
  })

  it('shows elapsed age once observation lags 5s or more', () => {
    render(
      <CurrentOperation
        status="RUNNING"
        markets={[]}
        observedAt="2026-12-18T09:00:00.000Z"
        statusObservation="fresh"
        onQuoteDetails={vi.fn()}
        onRefresh={vi.fn()}
      />,
    )

    const pill = screen.getByRole('button', { name: /Refresh overview data$/ })
    expect(pill).toHaveTextContent(/^Live$/)

    act(() => {
      vi.advanceTimersByTime(4_000)
    })
    expect(pill).toHaveTextContent(/^Live$/)

    act(() => {
      vi.advanceTimersByTime(1_000)
    })
    expect(pill).toHaveTextContent('Live · 5s ago')

    act(() => {
      vi.advanceTimersByTime(55_000)
    })
    expect(pill).toHaveTextContent('Live · 1m ago')
  })

  it('resets cleanly and resumes ticking when a fresh observation arrives after >1h stale data', () => {
    const { rerender } = render(
      <CurrentOperation
        status="STALE"
        markets={[]}
        observedAt="2026-12-18T07:00:00.000Z"
        statusObservation="stale"
        onQuoteDetails={vi.fn()}
        onRefresh={vi.fn()}
      />,
    )

    const pill = screen.getByRole('button', { name: /Refresh overview data$/ })
    expect(pill.textContent).toMatch(/^Stale · \d{2}:\d{2}:\d{2}$/)

    vi.setSystemTime(new Date('2026-12-18T11:00:00.000Z'))
    rerender(
      <CurrentOperation
        status="RUNNING"
        markets={[]}
        observedAt="2026-12-18T11:00:00.000Z"
        statusObservation="fresh"
        onQuoteDetails={vi.fn()}
        onRefresh={vi.fn()}
      />,
    )
    expect(pill).toHaveTextContent(/^Live$/)

    act(() => {
      vi.advanceTimersByTime(5_000)
    })
    expect(pill).toHaveTextContent('Live · 5s ago')
  })

  it('keeps Snapshot prefix rather than Unverified when a non-fresh observation is under 5s old', () => {
    render(
      <CurrentOperation
        status="STOPPED"
        markets={[]}
        observedAt="2026-12-18T08:59:59.000Z"
        statusObservation="unknown"
        onQuoteDetails={vi.fn()}
      />,
    )

    expect(screen.getByText('Snapshot')).toBeInTheDocument()
    expect(screen.queryByText('Unverified')).not.toBeInTheDocument()
  })
})


describe('Missing Spot quote sizing', () => {
  it.each(['buy', 'sell'] as const)('shows the %s proposal sizing only for the current snapshot', (side) => {
    const market = completionOverview.markets[0]
    const example = market.sides.find((entry) => entry.side === 'buy')!
    const detail = `Spot ${side.toUpperCase()} after skew is below minimum.`
    const blocked = {
      ...example, side, activity: { ...example.activity!, detail },
      diagnosis: { ...example.diagnosis!, next_action: detail,
        skew_sizing: { budget_quote: '0.35004', minimum_quote: '0.9344', minimum_base: '9.344', price: '0.1' } },
    }
    const current = { ...market, sides: [blocked] }
    const props = { status: 'RUNNING' as const, observedAt: null, statusObservation: 'fresh' as const,
      onQuoteDetails: vi.fn(), onRefresh: vi.fn() }
    const { rerender } = render(<CurrentOperation {...props} markets={[current]} />)
    expect(screen.getAllByText(detail)).toHaveLength(1)
    expect(screen.getByText(/After skew/)).toHaveTextContent(/0\.35004.* USDT.*minimum.*0\.9344.* USDT.*9\.344.* LIFE/)
    rerender(<CurrentOperation {...props} markets={[{ ...current, observation: 'session_mismatch' }]} />)
    expect(screen.queryByText(/After skew/)).not.toBeInTheDocument()
  })
})
