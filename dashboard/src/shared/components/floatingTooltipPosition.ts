export interface FloatingTooltipAnchor {
  x: number
  y: number
}

interface Size {
  width: number
  height: number
}

interface Viewport {
  width: number
  height: number
}

export function anchorFromElement(element: Element): FloatingTooltipAnchor {
  const rect = element.getBoundingClientRect()
  return {
    x: rect.left + rect.width / 2,
    y: rect.top + Math.min(rect.height / 2, 96),
  }
}

export function computeFloatingTooltipPosition(
  anchor: FloatingTooltipAnchor,
  size: Size,
  viewport: Viewport,
  offset = 14,
  viewportPadding = 12,
): FloatingTooltipAnchor {
  const maxX = Math.max(viewportPadding, viewport.width - size.width - viewportPadding)
  const maxY = Math.max(viewportPadding, viewport.height - size.height - viewportPadding)

  const rightCandidate = anchor.x + offset
  const leftCandidate = anchor.x - offset - size.width
  const preferredX = rightCandidate + size.width <= viewport.width - viewportPadding
    ? rightCandidate
    : leftCandidate >= viewportPadding
      ? leftCandidate
      : rightCandidate

  const preferredY = anchor.y - size.height / 2

  return {
    x: Math.round(Math.min(maxX, Math.max(viewportPadding, preferredX))),
    y: Math.round(Math.min(maxY, Math.max(viewportPadding, preferredY))),
  }
}
