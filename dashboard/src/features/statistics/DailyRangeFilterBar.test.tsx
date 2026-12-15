import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { DailyRangeFilterBar } from './DailyRangeFilterBar'

describe('DailyRangeFilterBar', () => {
  it('hides the calendar picker and date inputs until Custom is clicked', () => {
    render(
      <DailyRangeFilterBar
        preset={7}
        fromDay=""
        toDay=""
        reportingTimezone="UTC"
        reportRange={{ startDay: '2026-11-10', endDay: '2026-11-17' }}
        onSelectPreset={vi.fn()}
        onApplyCustomRange={vi.fn()}
      />,
    )

    expect(screen.queryByRole('dialog', { name: 'Custom date range' })).not.toBeInTheDocument()
    expect(screen.queryByLabelText('From day (Inclusive)')).not.toBeInTheDocument()
    expect(screen.queryByLabelText('To day (Exclusive)')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Custom' })).toHaveAttribute('aria-expanded', 'false')
  })

  it('opens the calendar on Custom click, allows picking a range on the grid, and applies it', async () => {
    const onApplyCustomRange = vi.fn()
    render(
      <DailyRangeFilterBar
        preset={7}
        fromDay=""
        toDay=""
        reportingTimezone="UTC"
        reportRange={{ startDay: '2026-11-10', endDay: '2026-11-17' }}
        onSelectPreset={vi.fn()}
        onApplyCustomRange={onApplyCustomRange}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: 'Custom' }))
    const dialog = screen.getByRole('dialog', { name: 'Custom date range' })
    expect(dialog).toBeInTheDocument()
    expect(within(dialog).getByText('November 2026')).toBeInTheDocument()

    // Apply stays disabled until both dates are selected.
    const applyButton = within(dialog).getByRole('button', { name: 'Apply' })
    expect(applyButton).toBeDisabled()

    // Select Nov 5 (inclusive) then Nov 12 (exclusive) directly on the calendar grid.
    fireEvent.click(within(dialog).getByRole('button', { name: /2026-11-05/ }))
    fireEvent.click(within(dialog).getByRole('button', { name: /2026-11-12/ }))

    expect(within(dialog).getByText('7 reporting days')).toBeInTheDocument()
    expect(applyButton).toBeEnabled()

    fireEvent.click(applyButton)
    expect(onApplyCustomRange).toHaveBeenCalledWith({ from: '2026-11-05', to: '2026-11-12' })
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Custom date range' })).not.toBeInTheDocument())
  })

  it('selects a single reporting day when clicking the same calendar day twice', () => {
    const onApplyCustomRange = vi.fn()
    render(
      <DailyRangeFilterBar
        preset={7}
        fromDay=""
        toDay=""
        reportingTimezone="UTC"
        reportRange={{ startDay: '2026-11-10', endDay: '2026-11-17' }}
        onSelectPreset={vi.fn()}
        onApplyCustomRange={onApplyCustomRange}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: 'Custom' }))
    const dialog = screen.getByRole('dialog', { name: 'Custom date range' })
    const nov10 = within(dialog).getByRole('button', { name: /2026-11-10/ })
    fireEvent.click(nov10)
    fireEvent.click(nov10)

    expect(within(dialog).getByText('1 reporting day')).toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Apply' }))
    expect(onApplyCustomRange).toHaveBeenCalledWith({ from: '2026-11-10', to: '2026-11-11' })
  })

  it('supports navigating across months to pick a multi-month range', () => {
    const onApplyCustomRange = vi.fn()
    render(
      <DailyRangeFilterBar
        preset={7}
        fromDay=""
        toDay=""
        reportingTimezone="UTC"
        reportRange={{ startDay: '2026-11-10', endDay: '2026-11-17' }}
        onSelectPreset={vi.fn()}
        onApplyCustomRange={onApplyCustomRange}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: 'Custom' }))
    const dialog = screen.getByRole('dialog', { name: 'Custom date range' })

    fireEvent.click(within(dialog).getByRole('button', { name: 'Previous month' }))
    expect(within(dialog).getByText('October 2026')).toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole('button', { name: /2026-10-28/ }))

    fireEvent.click(within(dialog).getByRole('button', { name: 'Next month' }))
    expect(within(dialog).getByText('November 2026')).toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole('button', { name: /2026-11-04/ }))

    expect(within(dialog).getByText('7 reporting days')).toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Apply' }))
    expect(onApplyCustomRange).toHaveBeenCalledWith({ from: '2026-10-28', to: '2026-11-04' })
  })

  it('shows the selected custom value on the Custom button once applied', () => {
    render(
      <DailyRangeFilterBar
        preset="custom"
        fromDay="2026-11-01"
        toDay="2026-11-10"
        reportingTimezone="UTC"
        reportRange={{ startDay: '2026-11-01', endDay: '2026-11-10' }}
        onSelectPreset={vi.fn()}
        onApplyCustomRange={vi.fn()}
      />,
    )

    const customButton = screen.getByRole('button', { name: /Custom/ })
    expect(customButton).toHaveAttribute('aria-pressed', 'true')
    expect(customButton).toHaveTextContent('2026-11-01 → 2026-11-10')
    expect(screen.queryByRole('dialog', { name: 'Custom date range' })).not.toBeInTheDocument()
  })

  it('blocks reversed and over-90-day ranges inline inside the calendar popover', () => {
    const onApplyCustomRange = vi.fn()
    render(
      <DailyRangeFilterBar
        preset={7}
        fromDay=""
        toDay=""
        reportingTimezone="UTC"
        reportRange={{ startDay: '2026-11-10', endDay: '2026-11-17' }}
        onSelectPreset={vi.fn()}
        onApplyCustomRange={onApplyCustomRange}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: 'Custom' }))
    const dialog = screen.getByRole('dialog', { name: 'Custom date range' })

    fireEvent.change(within(dialog).getByLabelText('From day (Inclusive)'), { target: { value: '2026-11-12' } })
    fireEvent.change(within(dialog).getByLabelText('To day (Exclusive)'), { target: { value: '2026-11-10' } })
    expect(within(dialog).getByRole('alert')).toHaveTextContent('reversed_range')
    expect(within(dialog).getByRole('button', { name: 'Apply' })).toBeDisabled()

    fireEvent.change(within(dialog).getByLabelText('From day (Inclusive)'), { target: { value: '2026-01-01' } })
    fireEvent.change(within(dialog).getByLabelText('To day (Exclusive)'), { target: { value: '2026-06-01' } })
    expect(within(dialog).getByRole('alert')).toHaveTextContent('range_too_large')
    expect(within(dialog).getByRole('button', { name: 'Apply' })).toBeDisabled()
    expect(onApplyCustomRange).not.toHaveBeenCalled()
  })

  it('dismisses on Escape without applying draft changes and restores focus to Custom', async () => {
    const onApplyCustomRange = vi.fn()
    render(
      <DailyRangeFilterBar
        preset={7}
        fromDay=""
        toDay=""
        reportingTimezone="UTC"
        reportRange={{ startDay: '2026-11-10', endDay: '2026-11-17' }}
        onSelectPreset={vi.fn()}
        onApplyCustomRange={onApplyCustomRange}
      />,
    )

    const customButton = screen.getByRole('button', { name: 'Custom' })
    fireEvent.click(customButton)
    const dialog = screen.getByRole('dialog', { name: 'Custom date range' })
    fireEvent.click(within(dialog).getByRole('button', { name: /2026-11-05/ }))

    fireEvent.keyDown(document, { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Custom date range' })).not.toBeInTheDocument())
    expect(onApplyCustomRange).not.toHaveBeenCalled()
    expect(document.activeElement).toBe(customButton)
  })
})
