import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { SessionEventsTimeline } from './SessionEventsTimeline'
import type { components } from '../../core/api/schema'

describe('SessionEventsTimeline', () => {
  const sampleEvents = [
    {
      id: 1,
      session_id: 'sess-123',
      event_type: 'step_changed',
      source: 'random_cycle_timer',
      new_profile: 'conservative_spread',
      payload: { note: 'Switched profile successfully on random cycle' },
      created_at: '2026-11-10T12:00:00Z',
    },
  ] as unknown as components['schemas']['MMEventViewOutput'][]

  it('renders timeline with events details', () => {
    render(<SessionEventsTimeline events={sampleEvents} />)

    expect(screen.getByText('Session Events Timeline')).toBeInTheDocument()
    expect(screen.getByText('step_changed')).toBeInTheDocument()
    expect(screen.getByText('source: random_cycle_timer')).toBeInTheDocument()
    expect(screen.getByText('conservative_spread')).toBeInTheDocument()
    expect(
      screen.getByText(/Switched profile successfully on random cycle/),
    ).toBeInTheDocument()
  })

  it('renders loading state when isLoading is true', () => {
    render(<SessionEventsTimeline isLoading={true} />)
    expect(screen.getByText('Loading session events…')).toBeInTheDocument()
  })

  it('renders empty message when no events exist', () => {
    render(<SessionEventsTimeline events={[]} showTechnicalLogs />)
    expect(screen.getByText('No session events recorded yet.')).toBeInTheDocument()
  })

  it('renders filter bar when filters and onFilterChange are provided', () => {
    const onFilterChange = vi.fn()
    render(
      <SessionEventsTimeline
        events={sampleEvents}
        filters={{ event_type: 'step_changed' }}
        onFilterChange={onFilterChange}
      />,
    )

    expect(screen.getByText('Events Filter')).toBeInTheDocument()
  })

  it('renders payload collapsed by default and expands on toggle', () => {
    const longEvents = [
      {
        ...sampleEvents[0],
        event_type: 'session_created',
        payload: { configuration: { catalogue: 'x'.repeat(500), request: 'y'.repeat(500) } },
      },
    ] as unknown as components['schemas']['MMEventViewOutput'][]
    render(<SessionEventsTimeline events={longEvents} />)

    const summary = screen.getByText(/payload \(1 keys\)/i)
    const details = summary.closest('details')
    expect(details).not.toBeNull()
    expect(details).not.toHaveAttribute('open')

    fireEvent.click(summary)
    expect(details).toHaveAttribute('open')
    const block = screen.getByText(/"configuration"/, { exact: false }).closest('pre')
    expect(block).toHaveClass('whitespace-pre-wrap', 'break-all', 'overflow-auto')
  })

  it('triggers onLoadMore when pagination button is clicked', () => {
    const onLoadMore = vi.fn()
    render(
      <SessionEventsTimeline
        events={sampleEvents}
        hasMore={true}
        onLoadMore={onLoadMore}
      />,
    )

    const loadMoreBtn = screen.getByRole('button', { name: /Load more events/i })
    fireEvent.click(loadMoreBtn)
    expect(onLoadMore).toHaveBeenCalledTimes(1)
  })

  it('requests server guard transitions and never labels them "Switched to Profile"', () => {
    const mixedEvents = [
      ...sampleEvents,
      {
        id: 2,
        session_id: 'sess-123',
        event_type: 'guard_changed',
        source: 'observer',
        old_profile: null,
        new_profile: 'follow_market',
        payload: {
          market: 'spot',
          previous: { reason_code: 'guard_recovering' },
          current: { ready: true },
        },
        created_at: '2026-11-10T12:01:00Z',
      },
    ] as unknown as components['schemas']['MMEventViewOutput'][]

    const onToggleTechnicalLogs = vi.fn()
    const { rerender } = render(<SessionEventsTimeline events={sampleEvents} onToggleTechnicalLogs={onToggleTechnicalLogs} />)

    expect(screen.queryByText(/Guard state updated/i)).not.toBeInTheDocument()
    expect(screen.getByText('Guard state changes are excluded by default.', { exact: false })).toBeInTheDocument()
    expect(screen.queryByText(/Hiding/i)).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Show all technical logs' }))
    expect(onToggleTechnicalLogs).toHaveBeenCalledTimes(1)

    rerender(<SessionEventsTimeline events={mixedEvents} showTechnicalLogs onToggleTechnicalLogs={onToggleTechnicalLogs} />)
    expect(screen.getByText(/Guard state updated \(SPOT\):/i)).toBeInTheDocument()
    expect(screen.queryByText(/Switched to Profile:/i)).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Hide guard changes' }))
    expect(onToggleTechnicalLogs).toHaveBeenCalledTimes(2)

    rerender(<SessionEventsTimeline events={mixedEvents} filters={{ event_type: 'guard_changed' }} onToggleTechnicalLogs={onToggleTechnicalLogs} />)
    expect(screen.getByText(/Guard state updated \(SPOT\):/i)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Show all technical logs' })).not.toBeInTheDocument()
  })

  it('reports a filtered empty page without asserting that session history is empty', () => {
    render(<SessionEventsTimeline events={[]} filters={{ limit: 10 }} onToggleTechnicalLogs={vi.fn()} />)
    expect(screen.getByText('No session events match the current filters.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Show all technical logs' })).toBeInTheDocument()
  })
})
