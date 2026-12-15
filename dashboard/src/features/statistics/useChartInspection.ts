import {
  type FocusEvent,
  type KeyboardEvent,
  type MouseEvent,
  useEffect,
  useRef,
  useState,
} from 'react'
import {
  anchorFromElement,
  type FloatingTooltipAnchor,
} from '../../shared/components/floatingTooltipPosition'

function pointerAnchor(event: MouseEvent<HTMLElement>): FloatingTooltipAnchor {
  if (event.clientX !== 0 || event.clientY !== 0) {
    return { x: event.clientX, y: event.clientY }
  }
  return anchorFromElement(event.currentTarget)
}

interface AnchoredKey {
  key: string
  anchor: FloatingTooltipAnchor
}

/**
 * Shared hover / keyboard focus / click-to-pin controller for interactive charts.
 * Drives a single viewport-clamped FloatingTooltip portal without touching layout.
 */
export function useChartInspection() {
  const containerRef = useRef<HTMLDivElement>(null)
  const [hovered, setHovered] = useState<AnchoredKey | null>(null)
  const [focused, setFocused] = useState<AnchoredKey | null>(null)
  const [pinned, setPinned] = useState<AnchoredKey | null>(null)
  const [selectedRowKey, setSelectedRowKey] = useState<string | null>(null)

  const tooltipTarget = hovered ?? focused ?? pinned
  const tooltipKey = tooltipTarget?.key ?? null
  const anchor = tooltipTarget?.anchor ?? null
  const activeKey = tooltipKey ?? selectedRowKey

  useEffect(() => {
    if (!pinned && !focused) return

    const dismissPinned = () => {
      setPinned(null)
    }

    const handleKeyDown = (event: globalThis.KeyboardEvent) => {
      if (event.key === 'Escape') {
        setPinned(null)
        setFocused(null)
        setHovered(null)
      }
    }

    const handlePointerDown = (event: PointerEvent) => {
      if (
        pinned &&
        containerRef.current &&
        event.target instanceof Node &&
        !containerRef.current.contains(event.target)
      ) {
        setPinned(null)
      }
    }

    window.addEventListener('keydown', handleKeyDown)
    window.addEventListener('scroll', dismissPinned, { capture: true, passive: true })
    window.addEventListener('resize', dismissPinned)
    document.addEventListener('pointerdown', handlePointerDown)

    return () => {
      window.removeEventListener('keydown', handleKeyDown)
      window.removeEventListener('scroll', dismissPinned, { capture: true })
      window.removeEventListener('resize', dismissPinned)
      document.removeEventListener('pointerdown', handlePointerDown)
    }
  }, [pinned, focused])

  const togglePinned = (key: string, element: HTMLElement) => {
    setSelectedRowKey(null)
    if (pinned?.key === key) {
      setPinned(null)
    } else {
      setPinned({ key, anchor: anchorFromElement(element) })
    }
  }

  const getItemHandlers = (key: string) => ({
    onMouseEnter: (event: MouseEvent<HTMLElement>) => {
      setHovered({ key, anchor: pointerAnchor(event) })
    },
    onMouseMove: (event: MouseEvent<HTMLElement>) => {
      setHovered({ key, anchor: pointerAnchor(event) })
    },
    onMouseLeave: () => {
      setHovered((prev) => (prev?.key === key ? null : prev))
    },
    onFocus: (event: FocusEvent<HTMLElement>) => {
      setFocused({ key, anchor: anchorFromElement(event.currentTarget) })
    },
    onBlur: () => {
      setFocused((prev) => (prev?.key === key ? null : prev))
    },
    onClick: (event: MouseEvent<HTMLElement>) => {
      togglePinned(key, event.currentTarget)
    },
    onKeyDown: (event: KeyboardEvent<HTMLElement>) => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault()
        togglePinned(key, event.currentTarget)
      } else if (event.key === 'Escape') {
        setPinned(null)
        setFocused(null)
      }
    },
  })

  const selectTableRow = (key: string) => {
    setPinned(null)
    setSelectedRowKey((prev) => (prev === key ? null : key))
  }

  return {
    containerRef,
    tooltipKey,
    activeKey,
    pinnedKey: pinned?.key ?? null,
    anchor,
    getItemHandlers,
    selectTableRow,
  }
}
