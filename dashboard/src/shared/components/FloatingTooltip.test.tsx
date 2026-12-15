import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { FloatingTooltip } from './FloatingTooltip'
import {
  anchorFromElement,
  computeFloatingTooltipPosition,
} from './floatingTooltipPosition'

describe('FloatingTooltip', () => {
  it('renders nothing when closed or anchor is null', () => {
    const { rerender } = render(
      <FloatingTooltip open={false} anchor={{ x: 100, y: 100 }}>
        Details
      </FloatingTooltip>,
    )
    expect(screen.queryByRole('tooltip')).not.toBeInTheDocument()

    rerender(
      <FloatingTooltip open={true} anchor={null}>
        Details
      </FloatingTooltip>,
    )
    expect(screen.queryByRole('tooltip')).not.toBeInTheDocument()
  })

  it('portals the tooltip into document.body with fixed positioning', () => {
    const { container } = render(
      <div style={{ overflow: 'hidden' }}>
        <FloatingTooltip open={true} anchor={{ x: 120, y: 200 }}>
          Portal content
        </FloatingTooltip>
      </div>,
    )

    const tooltip = screen.getByRole('tooltip')
    expect(tooltip).toHaveTextContent('Portal content')
    expect(container.contains(tooltip)).toBe(false)
    expect(document.body.contains(tooltip)).toBe(true)
    expect(tooltip).toHaveClass('fixed', 'pointer-events-none')
  })

  it('flips horizontally to the left when overflowing the right viewport edge', () => {
    const pos = computeFloatingTooltipPosition(
      { x: 960, y: 300 },
      { width: 200, height: 100 },
      { width: 1000, height: 800 },
      14,
      12,
    )
    expect(pos.x).toBe(960 - 14 - 200)
    expect(pos.y).toBe(250)
  })

  it('clamps vertically inside viewport padding at top and bottom edges', () => {
    const topClamped = computeFloatingTooltipPosition(
      { x: 200, y: 10 },
      { width: 200, height: 120 },
      { width: 1000, height: 800 },
      14,
      12,
    )
    expect(topClamped.y).toBe(12)

    const bottomClamped = computeFloatingTooltipPosition(
      { x: 200, y: 790 },
      { width: 200, height: 120 },
      { width: 1000, height: 800 },
      14,
      12,
    )
    expect(bottomClamped.y).toBe(800 - 120 - 12)
  })

  it('derives an anchor from an element bounding rect', () => {
    const el = document.createElement('div')
    el.getBoundingClientRect = () => ({
      left: 100,
      top: 50,
      width: 60,
      height: 120,
      right: 160,
      bottom: 170,
      x: 100,
      y: 50,
      toJSON: () => ({}),
    })
    expect(anchorFromElement(el)).toEqual({ x: 130, y: 110 })
  })
})
