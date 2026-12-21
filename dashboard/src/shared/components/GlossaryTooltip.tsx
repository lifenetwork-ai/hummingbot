import { useId, useState } from 'react'
import { HelpCircle } from 'lucide-react'
import { cn } from '../utils/cn'
import { GLOSSARY, type GlossaryEntry, type GlossaryKey } from '../utils/glossary'
import { FloatingTooltip } from './FloatingTooltip'
import { anchorFromElement, type FloatingTooltipAnchor } from './floatingTooltipPosition'

export interface GlossaryTooltipProps {
  term?: GlossaryKey
  entry?: GlossaryEntry
  label?: string
  className?: string
  iconSize?: number
}

/**
 * Accessible inline "(?)" glossary trigger backed by FloatingTooltip portal
 * so hovering/focusing never causes layout shift or clipping inside cards/tables.
 */
export function GlossaryTooltip({
  term,
  entry,
  label,
  className,
  iconSize = 13,
}: GlossaryTooltipProps) {
  const resolved: GlossaryEntry | null = entry ?? (term ? GLOSSARY[term] : null)
  const tooltipId = useId()
  const [anchor, setAnchor] = useState<FloatingTooltipAnchor | null>(null)

  if (!resolved) return null

  const openFromEvent = (target: Element) => {
    setAnchor(anchorFromElement(target))
  }

  return (
    <span className="inline-flex items-center align-middle">
      <button
        type="button"
        aria-label={label ?? `Explain ${resolved.title}`}
        aria-describedby={anchor ? tooltipId : undefined}
        onMouseEnter={(e) => openFromEvent(e.currentTarget)}
        onMouseLeave={() => setAnchor(null)}
        onFocus={(e) => openFromEvent(e.currentTarget)}
        onBlur={() => setAnchor(null)}
        onClick={(e) => {
          e.stopPropagation()
          setAnchor((prev) => (prev ? null : anchorFromElement(e.currentTarget)))
        }}
        className={cn(
          'inline-flex items-center justify-center rounded-full p-0.5 text-app-muted transition-colors hover:text-app-action focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action',
          className,
        )}
      >
        <HelpCircle size={iconSize} aria-hidden="true" />
      </button>

      <FloatingTooltip open={anchor !== null} anchor={anchor} id={tooltipId} className="max-w-xs">
        <div className="space-y-1">
          <div className="font-semibold text-app-text">{resolved.title}</div>
          <p className="text-[11px] leading-relaxed text-app-muted">{resolved.summary}</p>
          {resolved.technicalNote && (
            <p className="border-t border-app-border/60 pt-1 font-mono text-[10px] text-app-muted">
              {resolved.technicalNote}
            </p>
          )}
        </div>
      </FloatingTooltip>
    </span>
  )
}
