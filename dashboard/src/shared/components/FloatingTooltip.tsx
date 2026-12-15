import { type PropsWithChildren, useLayoutEffect, useRef } from 'react'
import { createPortal } from 'react-dom'
import { cn } from '../utils/cn'
import {
  computeFloatingTooltipPosition,
  type FloatingTooltipAnchor,
} from './floatingTooltipPosition'

export interface FloatingTooltipProps extends PropsWithChildren {
  open: boolean
  anchor: FloatingTooltipAnchor | null
  id?: string
  className?: string
  offset?: number
  viewportPadding?: number
}

/**
 * Viewport-clamped floating tooltip rendered via a document.body portal.
 * Escapes overflow-x-auto / overflow-hidden containers so hovering never
 * spawns scrollbars, clips content, or shifts surrounding layout.
 */
export function FloatingTooltip({
  open,
  anchor,
  id,
  className,
  offset = 14,
  viewportPadding = 12,
  children,
}: FloatingTooltipProps) {
  const tooltipRef = useRef<HTMLDivElement>(null)
  const lastSizeRef = useRef({ width: 0, height: 0 })

  useLayoutEffect(() => {
    if (!open || !anchor) return
    const node = tooltipRef.current
    if (!node) return

    const width = node.offsetWidth
    const height = node.offsetHeight
    lastSizeRef.current = { width, height }

    const pos = computeFloatingTooltipPosition(
      anchor,
      { width, height },
      { width: window.innerWidth, height: window.innerHeight },
      offset,
      viewportPadding,
    )
    node.style.transform = `translate3d(${pos.x}px, ${pos.y}px, 0)`
  }, [open, anchor, offset, viewportPadding, children])

  if (!open || !anchor || typeof document === 'undefined') {
    return null
  }

  const initialPos = computeFloatingTooltipPosition(
    anchor,
    lastSizeRef.current,
    {
      width: typeof window !== 'undefined' ? window.innerWidth : 1280,
      height: typeof window !== 'undefined' ? window.innerHeight : 720,
    },
    offset,
    viewportPadding,
  )

  return createPortal(
    <div
      ref={tooltipRef}
      id={id}
      role="tooltip"
      className={cn(
        'pointer-events-none fixed left-0 top-0 z-[70] select-none rounded-card border border-app-border/90 bg-app-surface/95 p-2.5 text-xs text-app-text shadow-lg backdrop-blur-md',
        className,
      )}
      style={{
        transform: `translate3d(${initialPos.x}px, ${initialPos.y}px, 0)`,
      }}
    >
      {children}
    </div>,
    document.body,
  )
}
