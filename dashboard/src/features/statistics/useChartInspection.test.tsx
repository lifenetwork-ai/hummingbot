import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { useChartInspection } from './useChartInspection'

function Harness() {
  const {
    containerRef,
    tooltipKey,
    activeKey,
    pinnedKey,
    anchor,
    getItemHandlers,
    selectTableRow,
  } = useChartInspection()

  return (
    <div>
      <button type="button">Outside</button>
      <div ref={containerRef} data-testid="chart-container">
        <div role="button" tabIndex={0} {...getItemHandlers('day-1')}>
          Day 1
        </div>
        <div role="button" tabIndex={0} {...getItemHandlers('day-2')}>
          Day 2
        </div>
        <button type="button" onClick={() => selectTableRow('day-2')}>
          Row 2
        </button>
      </div>
      <div data-testid="state">
        {JSON.stringify({ tooltipKey, activeKey, pinnedKey, anchor })}
      </div>
    </div>
  )
}

describe('useChartInspection', () => {
  it('tracks hover enter/move/leave coordinates and clears on leave', () => {
    render(<Harness />)
    const day1 = screen.getByRole('button', { name: 'Day 1' })

    fireEvent.mouseEnter(day1, { clientX: 120, clientY: 80 })
    expect(screen.getByTestId('state')).toHaveTextContent('"tooltipKey":"day-1"')
    expect(screen.getByTestId('state')).toHaveTextContent('"x":120,"y":80')

    fireEvent.mouseMove(day1, { clientX: 150, clientY: 95 })
    expect(screen.getByTestId('state')).toHaveTextContent('"x":150,"y":95')

    fireEvent.mouseLeave(day1)
    expect(screen.getByTestId('state')).toHaveTextContent('"tooltipKey":null')
  })

  it('tracks keyboard focus, Enter/Space pinning, and Escape dismissal', () => {
    render(<Harness />)
    const day1 = screen.getByRole('button', { name: 'Day 1' })

    fireEvent.focus(day1)
    expect(screen.getByTestId('state')).toHaveTextContent('"tooltipKey":"day-1"')

    fireEvent.keyDown(day1, { key: 'Enter' })
    expect(screen.getByTestId('state')).toHaveTextContent('"pinnedKey":"day-1"')

    fireEvent.blur(day1)
    expect(screen.getByTestId('state')).toHaveTextContent('"tooltipKey":"day-1"')

    fireEvent.keyDown(day1, { key: 'Escape' })
    expect(screen.getByTestId('state')).toHaveTextContent('"pinnedKey":null')
    expect(screen.getByTestId('state')).toHaveTextContent('"tooltipKey":null')
  })

  it('dismisses pinned inspection on scroll or outside pointerdown', () => {
    render(<Harness />)
    const day1 = screen.getByRole('button', { name: 'Day 1' })
    const outside = screen.getByRole('button', { name: 'Outside' })

    fireEvent.click(day1)
    expect(screen.getByTestId('state')).toHaveTextContent('"pinnedKey":"day-1"')

    fireEvent.pointerDown(outside)
    expect(screen.getByTestId('state')).toHaveTextContent('"pinnedKey":null')

    fireEvent.click(day1)
    expect(screen.getByTestId('state')).toHaveTextContent('"pinnedKey":"day-1"')

    fireEvent.scroll(window)
    expect(screen.getByTestId('state')).toHaveTextContent('"pinnedKey":null')
  })

  it('highlights table row selection without opening a floating tooltip', () => {
    render(<Harness />)
    const row2 = screen.getByRole('button', { name: 'Row 2' })

    fireEvent.click(row2)
    expect(screen.getByTestId('state')).toHaveTextContent('"activeKey":"day-2"')
    expect(screen.getByTestId('state')).toHaveTextContent('"tooltipKey":null')

    fireEvent.click(row2)
    expect(screen.getByTestId('state')).toHaveTextContent('"activeKey":null')
  })
})
