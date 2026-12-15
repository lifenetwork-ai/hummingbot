import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { AnimatePresence, motion, useReducedMotion } from 'framer-motion'
import { Calendar, CalendarRange, ChevronDown, ChevronLeft, ChevronRight, X } from 'lucide-react'
import {
  REPORTING_PRESETS,
  REPORTING_RANGE_LIMIT_DAYS,
  dayInZone,
  type ReportingPreset,
  type ReportingPresetDays,
} from '../reporting/rangePresets'
import { validateReportingRange } from '../reporting/model'
import { cn } from '../../shared/utils/cn'
import {
  WEEKDAY_LABELS,
  buildMonthCalendarGrid,
  diffIsoDays,
  formatAccessibleDay,
  formatMonthHeading,
  formatRangeValidationError,
  parseIsoDayParts,
  shiftIsoDay,
  shiftMonth,
} from './calendarDates'

export interface DailyRangeFilterBarProps {
  preset: ReportingPreset
  fromDay: string
  toDay: string
  reportingTimezone: string | null
  reportRange?: { startDay: string; endDay: string } | null
  refreshing?: boolean
  onSelectPreset: (days: ReportingPresetDays) => void
  onApplyCustomRange: (range: { from: string; to: string }) => void
}

interface PopoverCoords {
  top: number
  left: number
}

const POPOVER_GAP = 8
const VIEWPORT_PADDING = 12

function computePopoverCoords(triggerRect: DOMRect, popoverRect: { width: number; height: number }): PopoverCoords {
  const viewportWidth = typeof window !== 'undefined' ? window.innerWidth : 1280
  const viewportHeight = typeof window !== 'undefined' ? window.innerHeight : 720

  const width = popoverRect.width || 336
  const height = popoverRect.height || 440

  const maxLeft = Math.max(VIEWPORT_PADDING, viewportWidth - width - VIEWPORT_PADDING)
  const left = Math.min(Math.max(VIEWPORT_PADDING, triggerRect.left), maxLeft)

  const belowTop = triggerRect.bottom + POPOVER_GAP
  const fitsBelow = belowTop + height <= viewportHeight - VIEWPORT_PADDING
  const aboveTop = triggerRect.top - POPOVER_GAP - height
  const top = fitsBelow
    ? belowTop
    : aboveTop >= VIEWPORT_PADDING
      ? aboveTop
      : Math.max(VIEWPORT_PADDING, viewportHeight - height - VIEWPORT_PADDING)

  return { top, left }
}

function initialMonthFor(fromDay: string, fallbackDay: string): { year: number; month: number } {
  const parts = parseIsoDayParts(fromDay) ?? parseIsoDayParts(fallbackDay)
  if (parts) return { year: parts.year, month: parts.month }
  const now = new Date()
  return { year: now.getUTCFullYear(), month: now.getUTCMonth() + 1 }
}

export function DailyRangeFilterBar({
  preset,
  fromDay,
  toDay,
  reportingTimezone,
  reportRange,
  refreshing = false,
  onSelectPreset,
  onApplyCustomRange,
}: DailyRangeFilterBarProps) {
  const popoverId = useId()
  const prefersReducedMotion = useReducedMotion()
  const triggerRef = useRef<HTMLButtonElement>(null)
  const popoverRef = useRef<HTMLDivElement>(null)

  const todayIso = useMemo(() => dayInZone(new Date(), reportingTimezone), [reportingTimezone])

  const [isOpen, setIsOpen] = useState(false)
  const [draftFrom, setDraftFrom] = useState(fromDay)
  const [draftTo, setDraftTo] = useState(toDay)
  const [hoveredDay, setHoveredDay] = useState<string | null>(null)
  const [viewMonth, setViewMonth] = useState(() => initialMonthFor(fromDay, reportRange?.startDay ?? todayIso))
  const [coords, setCoords] = useState<PopoverCoords>({ top: 0, left: 0 })

  const openPopover = () => {
    setDraftFrom(fromDay)
    setDraftTo(toDay)
    setHoveredDay(null)
    setViewMonth(initialMonthFor(fromDay, reportRange?.startDay ?? todayIso))
    setIsOpen(true)
  }

  const closePopover = (restoreFocus = false) => {
    setIsOpen(false)
    setHoveredDay(null)
    if (restoreFocus) {
      triggerRef.current?.focus()
    }
  }

  const togglePopover = () => {
    if (isOpen) {
      closePopover(false)
    } else {
      openPopover()
    }
  }

  // Position the portal popover relative to the Custom button and keep it viewport-clamped.
  useLayoutEffect(() => {
    if (!isOpen) return
    const updatePosition = () => {
      const trigger = triggerRef.current
      if (!trigger) return
      const triggerRect = trigger.getBoundingClientRect()
      const pop = popoverRef.current
      const popSize = {
        width: pop?.offsetWidth ?? 336,
        height: pop?.offsetHeight ?? 440,
      }
      setCoords(computePopoverCoords(triggerRect, popSize))
    }

    updatePosition()
    window.addEventListener('resize', updatePosition)
    window.addEventListener('scroll', updatePosition, { passive: true, capture: true })
    return () => {
      window.removeEventListener('resize', updatePosition)
      window.removeEventListener('scroll', updatePosition, { capture: true })
    }
  }, [isOpen, viewMonth])

  // Close on Escape (returning focus to trigger) or pointer click outside.
  useEffect(() => {
    if (!isOpen) return
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault()
        closePopover(true)
      }
    }
    const handlePointerDown = (event: MouseEvent) => {
      const target = event.target as Node | null
      if (!target) return
      if (popoverRef.current?.contains(target) || triggerRef.current?.contains(target)) {
        return
      }
      closePopover(false)
    }
    document.addEventListener('keydown', handleKeyDown)
    document.addEventListener('mousedown', handlePointerDown)
    return () => {
      document.removeEventListener('keydown', handleKeyDown)
      document.removeEventListener('mousedown', handlePointerDown)
    }
  }, [isOpen])

  const cells = useMemo(
    () => buildMonthCalendarGrid(viewMonth.year, viewMonth.month),
    [viewMonth.year, viewMonth.month],
  )

  const hasBothDraftDates = Boolean(draftFrom && draftTo)
  const draftValidation = useMemo(() => {
    if (!draftFrom && !draftTo) return { valid: true as const }
    return validateReportingRange({
      ...(draftFrom ? { from: draftFrom } : {}),
      ...(draftTo ? { to: draftTo } : {}),
    })
  }, [draftFrom, draftTo])

  const draftSpanDays = hasBothDraftDates && draftValidation.valid ? diffIsoDays(draftFrom, draftTo) : null
  const canApply = hasBothDraftDates && draftValidation.valid

  // Preview end date while selecting the second date on the calendar.
  const previewEnd = draftTo || (draftFrom && hoveredDay && hoveredDay > draftFrom ? hoveredDay : '')

  const handleDayClick = (iso: string) => {
    if (!draftFrom || draftTo) {
      setDraftFrom(iso)
      setDraftTo('')
      return
    }
    if (iso > draftFrom) {
      setDraftTo(iso)
      return
    }
    if (iso === draftFrom) {
      const nextDay = shiftIsoDay(iso, 1)
      if (nextDay) {
        setDraftTo(nextDay)
      }
      return
    }
    setDraftFrom(iso)
    setDraftTo('')
  }

  const handleFromInputChange = (value: string) => {
    setDraftFrom(value)
    const parts = parseIsoDayParts(value)
    if (parts) {
      setViewMonth({ year: parts.year, month: parts.month })
    }
  }

  const handleToInputChange = (value: string) => {
    setDraftTo(value)
    const parts = parseIsoDayParts(value)
    if (parts) {
      setViewMonth({ year: parts.year, month: parts.month })
    }
  }

  const handleApply = () => {
    if (!canApply) return
    onApplyCustomRange({ from: draftFrom, to: draftTo })
    closePopover(true)
  }

  const hasAppliedCustomRange = preset === 'custom' && Boolean(fromDay && toDay)

  return (
    <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2.5 rounded-card border border-app-border bg-app-surface px-3.5 py-2.5 text-xs">
      <div className="flex flex-wrap items-center gap-2.5">
        <span className="flex items-center gap-1.5 font-semibold text-app-muted">
          <Calendar size={14} aria-hidden="true" className="shrink-0" />
          <span>Time range</span>
        </span>

        <div
          className="inline-flex flex-wrap items-center overflow-hidden rounded-button border border-app-border bg-app-surface-muted/40"
          role="group"
          aria-label="Quick range presets"
        >
          {REPORTING_PRESETS.map(({ days, label }) => {
            const isActive = preset === days
            return (
              <button
                key={days}
                type="button"
                aria-pressed={isActive}
                onClick={() => {
                  closePopover(false)
                  onSelectPreset(days)
                }}
                className={cn(
                  'min-h-9 border-r border-app-border px-3 text-xs font-medium transition-colors',
                  'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-app-action',
                  isActive
                    ? 'bg-app-action font-semibold text-white'
                    : 'bg-transparent text-app-muted hover:bg-app-surface hover:text-app-text',
                )}
              >
                {label}
              </button>
            )
          })}

          <button
            ref={triggerRef}
            type="button"
            aria-pressed={preset === 'custom'}
            aria-expanded={isOpen}
            aria-haspopup="dialog"
            aria-controls={isOpen ? popoverId : undefined}
            onClick={togglePopover}
            className={cn(
              'inline-flex min-h-9 items-center gap-1.5 px-3 text-xs font-medium transition-colors',
              'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-app-action',
              preset === 'custom'
                ? 'bg-app-action font-semibold text-white'
                : isOpen
                  ? 'bg-app-surface text-app-text'
                  : 'bg-transparent text-app-muted hover:bg-app-surface hover:text-app-text',
            )}
          >
            <CalendarRange size={13} aria-hidden="true" className="shrink-0" />
            <span>Custom</span>
            {hasAppliedCustomRange && (
              <>
                <span
                  aria-hidden="true"
                  className="h-3 w-px bg-white/35"
                />
                <span className="font-mono text-[11px] font-medium tabular-nums">
                  {fromDay} → {toDay}
                </span>
              </>
            )}
            <ChevronDown
              size={13}
              aria-hidden="true"
              className={cn('shrink-0 transition-transform duration-150', isOpen && 'rotate-180')}
            />
          </button>
        </div>
      </div>

      <div className="text-xs text-app-muted">
        {refreshing ? 'Updating statistics...' : reportRange && (
          <span className="tabular-nums">
            Report range: {reportRange.startDay} to {reportRange.endDay} (exclusive)
          </span>
        )}
      </div>

      {typeof document !== 'undefined' && createPortal(
        <AnimatePresence initial={false}>
          {isOpen && (
            <motion.div
              ref={popoverRef}
              id={popoverId}
              role="dialog"
              aria-label="Custom date range"
              initial={prefersReducedMotion ? false : { opacity: 0, y: -4 }}
              animate={{ opacity: 1, y: 0 }}
              exit={prefersReducedMotion ? { opacity: 0 } : { opacity: 0, y: -4 }}
              transition={{ duration: 0.16, ease: [0.16, 1, 0.3, 1] }}
              style={{ top: coords.top, left: coords.left }}
              className="fixed z-[75] w-[min(340px,calc(100vw-24px))] rounded-card border border-app-border bg-app-surface p-3.5 text-xs text-app-text shadow-report"
            >
              {/* Popover Header */}
              <div className="mb-3 flex items-center justify-between gap-2">
                <div className="min-w-0">
                  <p className="text-sm font-semibold text-app-text">Custom range</p>
                  <p className="truncate text-[11px] text-app-muted">
                    Max {REPORTING_RANGE_LIMIT_DAYS} days · {reportingTimezone ?? 'Reporting timezone'}
                  </p>
                </div>
                <button
                  type="button"
                  onClick={() => closePopover(true)}
                  aria-label="Close calendar"
                  className="flex h-8 w-8 shrink-0 items-center justify-center rounded-button text-app-muted transition-colors hover:bg-app-surface-muted hover:text-app-text focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
                >
                  <X size={15} aria-hidden="true" />
                </button>
              </div>

              {/* Month Navigation */}
              <div className="mb-2 flex items-center justify-between">
                <button
                  type="button"
                  onClick={() => setViewMonth((prev) => shiftMonth(prev.year, prev.month, -1))}
                  aria-label="Previous month"
                  className="flex h-8 w-8 items-center justify-center rounded-button border border-app-border bg-app-surface text-app-muted transition-colors hover:border-app-action/50 hover:text-app-text focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
                >
                  <ChevronLeft size={15} aria-hidden="true" />
                </button>
                <span className="text-sm font-semibold text-app-text">
                  {formatMonthHeading(viewMonth.year, viewMonth.month)}
                </span>
                <button
                  type="button"
                  onClick={() => setViewMonth((prev) => shiftMonth(prev.year, prev.month, 1))}
                  aria-label="Next month"
                  className="flex h-8 w-8 items-center justify-center rounded-button border border-app-border bg-app-surface text-app-muted transition-colors hover:border-app-action/50 hover:text-app-text focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
                >
                  <ChevronRight size={15} aria-hidden="true" />
                </button>
              </div>

              {/* Weekday Headers */}
              <div className="mb-1 grid grid-cols-7 text-center text-[11px] font-medium text-app-muted" aria-hidden="true">
                {WEEKDAY_LABELS.map((day) => (
                  <span key={day} className="py-1">{day}</span>
                ))}
              </div>

              {/* Calendar Grid */}
              <div
                className="grid grid-cols-7 gap-y-0.5"
                onMouseLeave={() => setHoveredDay(null)}
              >
                {cells.map((cell) => {
                  const isStart = Boolean(draftFrom) && cell.iso === draftFrom
                  const isEnd = Boolean(previewEnd) && cell.iso === previewEnd
                  const isIncluded = Boolean(draftFrom && previewEnd && cell.iso > draftFrom && cell.iso < previewEnd)
                  const isToday = cell.iso === todayIso
                  const isOverLimit = Boolean(
                    draftFrom
                    && !draftTo
                    && cell.iso > draftFrom
                    && (diffIsoDays(draftFrom, cell.iso) ?? 0) > REPORTING_RANGE_LIMIT_DAYS,
                  )

                  return (
                    <button
                      key={cell.iso}
                      type="button"
                      data-day={cell.iso}
                      aria-label={formatAccessibleDay(cell.iso)}
                      aria-pressed={isStart || (Boolean(draftTo) && cell.iso === draftTo)}
                      onClick={() => handleDayClick(cell.iso)}
                      onMouseEnter={() => {
                        if (draftFrom && !draftTo) setHoveredDay(cell.iso)
                      }}
                      className={cn(
                        'relative flex h-9 items-center justify-center text-xs tabular-nums transition-colors',
                        'focus-visible:z-10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action',
                        !cell.inCurrentMonth && !isStart && !isEnd && !isIncluded && 'text-app-muted/45',
                        cell.inCurrentMonth && !isStart && !isEnd && !isIncluded && 'text-app-text hover:bg-app-surface-muted',
                        !cell.inCurrentMonth && !isStart && !isEnd && !isIncluded && 'hover:bg-app-surface-muted/60',
                        isIncluded && 'bg-app-action/15 text-app-text',
                        isStart && (previewEnd ? 'rounded-l-button bg-app-action font-semibold text-white' : 'rounded-button bg-app-action font-semibold text-white'),
                        isEnd && 'rounded-r-button border border-dashed border-app-action bg-app-action/10 font-semibold text-app-action',
                        !isStart && !isEnd && !isIncluded && 'rounded-button',
                        isOverLimit && !isStart && 'opacity-45',
                      )}
                    >
                      <span>{cell.dayOfMonth}</span>
                      {isToday && (
                        <span
                          aria-hidden="true"
                          className={cn(
                            'absolute bottom-1 h-1 w-1 rounded-full',
                            isStart ? 'bg-white' : 'bg-app-action',
                          )}
                        />
                      )}
                    </button>
                  )
                })}
              </div>

              {/* Compact Visual Legend */}
              <div className="mt-2.5 flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-app-border/70 pt-2 text-[11px] text-app-muted">
                <span className="inline-flex items-center gap-1.5">
                  <span aria-hidden="true" className="h-2.5 w-2.5 rounded-sm bg-app-action" />
                  <span>From (incl.)</span>
                </span>
                <span className="inline-flex items-center gap-1.5">
                  <span aria-hidden="true" className="h-2.5 w-2.5 rounded-sm bg-app-action/20" />
                  <span>Included</span>
                </span>
                <span className="inline-flex items-center gap-1.5">
                  <span aria-hidden="true" className="h-2.5 w-2.5 rounded-sm border border-dashed border-app-action bg-app-action/10" />
                  <span>To (excl.)</span>
                </span>
              </div>

              {/* Direct Date Inputs */}
              <div className="mt-3 grid grid-cols-2 gap-2.5">
                <div className="grid gap-1">
                  <label htmlFor="from-day" className="text-[11px] font-medium text-app-muted">
                    From day (Inclusive)
                  </label>
                  <input
                    id="from-day"
                    type="date"
                    value={draftFrom}
                    onChange={(event) => handleFromInputChange(event.target.value)}
                    className="h-9 w-full rounded-button border border-app-border bg-app-surface px-2 font-mono text-xs tabular-nums text-app-text transition-colors focus:border-app-action focus:outline-none focus:ring-2 focus:ring-app-action/15"
                  />
                </div>
                <div className="grid gap-1">
                  <label htmlFor="to-day" className="text-[11px] font-medium text-app-muted">
                    To day (Exclusive)
                  </label>
                  <input
                    id="to-day"
                    type="date"
                    value={draftTo}
                    onChange={(event) => handleToInputChange(event.target.value)}
                    className="h-9 w-full rounded-button border border-app-border bg-app-surface px-2 font-mono text-xs tabular-nums text-app-text transition-colors focus:border-app-action focus:outline-none focus:ring-2 focus:ring-app-action/15"
                  />
                </div>
              </div>

              {/* Selection Summary or Validation Alert */}
              <div className="mt-2.5 min-h-[1.25rem]">
                {!draftValidation.valid && hasBothDraftDates ? (
                  <p role="alert" className="text-[11px] font-medium text-app-danger">
                    Invalid date range: {formatRangeValidationError(draftValidation)}
                  </p>
                ) : draftSpanDays !== null ? (
                  <p className="text-[11px] tabular-nums text-app-muted">
                    <span className="font-semibold text-app-text">
                      {draftSpanDays} {draftSpanDays === 1 ? 'reporting day' : 'reporting days'}
                    </span>
                    {' · '}
                    <span className="font-mono">{draftFrom} → {draftTo}</span> (excl.)
                  </p>
                ) : draftFrom && !draftTo ? (
                  <p className="text-[11px] text-app-muted">
                    Start <span className="font-mono text-app-text">{draftFrom}</span> · pick an end day (excl.) or click again for 1 day.
                  </p>
                ) : !draftFrom && draftTo ? (
                  <p className="text-[11px] text-app-muted">
                    End <span className="font-mono text-app-text">{draftTo}</span> (excl.) · pick a start day (incl.).
                  </p>
                ) : (
                  <p className="text-[11px] text-app-muted">
                    Select a start date (inclusive) and end date (exclusive).
                  </p>
                )}
              </div>

              {/* Popover Footer */}
              <div className="mt-3 flex items-center justify-between gap-2 border-t border-app-border/70 pt-3">
                <div>
                  {(draftFrom || draftTo) && (
                    <button
                      type="button"
                      onClick={() => {
                        setDraftFrom('')
                        setDraftTo('')
                        setHoveredDay(null)
                      }}
                      className="min-h-8 rounded-button px-2 text-xs font-medium text-app-muted transition-colors hover:bg-app-surface-muted hover:text-app-text focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
                    >
                      Clear
                    </button>
                  )}
                </div>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    onClick={() => closePopover(true)}
                    className="min-h-8 rounded-button border border-app-border bg-app-surface px-3 text-xs font-medium text-app-muted transition-colors hover:border-app-action/50 hover:text-app-text focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
                  >
                    Cancel
                  </button>
                  <button
                    type="button"
                    disabled={!canApply}
                    onClick={handleApply}
                    className="min-h-8 rounded-button bg-app-action px-3.5 text-xs font-semibold text-white transition-colors hover:bg-app-action-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action focus-visible:ring-offset-1 focus-visible:ring-offset-app-surface disabled:cursor-not-allowed disabled:opacity-45"
                  >
                    Apply
                  </button>
                </div>
              </div>
            </motion.div>
          )}
        </AnimatePresence>,
        document.body,
      )}
    </div>
  )
}
