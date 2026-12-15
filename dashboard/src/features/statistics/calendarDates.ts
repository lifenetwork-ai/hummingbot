import { REPORTING_RANGE_LIMIT_DAYS } from '../reporting/rangePresets'
import type { RangeValidation } from '../reporting/model'

const DAY_MS = 86_400_000
const ISO_DAY_RE = /^(\d{4})-(\d{2})-(\d{2})$/

export interface IsoDayParts {
  year: number
  month: number // 1-12
  day: number // 1-31
}

export interface CalendarCell {
  iso: string
  dayOfMonth: number
  inCurrentMonth: boolean
}

export const WEEKDAY_LABELS = ['Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa', 'Su'] as const

const MONTH_HEADING_FORMATTER = new Intl.DateTimeFormat('en-US', {
  month: 'long',
  year: 'numeric',
  timeZone: 'UTC',
})

const ACCESSIBLE_DAY_FORMATTER = new Intl.DateTimeFormat('en-US', {
  weekday: 'short',
  month: 'short',
  day: 'numeric',
  year: 'numeric',
  timeZone: 'UTC',
})

export function parseIsoDayParts(value: string): IsoDayParts | null {
  const match = ISO_DAY_RE.exec(value)
  if (!match) return null
  const year = Number(match[1])
  const month = Number(match[2])
  const day = Number(match[3])
  const utc = new Date(Date.UTC(year, month - 1, day))
  if (
    utc.getUTCFullYear() !== year
    || utc.getUTCMonth() !== month - 1
    || utc.getUTCDate() !== day
  ) {
    return null
  }
  return { year, month, day }
}

export function formatIsoDay(year: number, month: number, day: number): string {
  return `${String(year).padStart(4, '0')}-${String(month).padStart(2, '0')}-${String(day).padStart(2, '0')}`
}

export function shiftIsoDay(iso: string, deltaDays: number): string | null {
  const parts = parseIsoDayParts(iso)
  if (!parts) return null
  const shifted = new Date(Date.UTC(parts.year, parts.month - 1, parts.day) + deltaDays * DAY_MS)
  return shifted.toISOString().slice(0, 10)
}

export function diffIsoDays(from: string, to: string): number | null {
  const fromParts = parseIsoDayParts(from)
  const toParts = parseIsoDayParts(to)
  if (!fromParts || !toParts) return null
  const fromMs = Date.UTC(fromParts.year, fromParts.month - 1, fromParts.day)
  const toMs = Date.UTC(toParts.year, toParts.month - 1, toParts.day)
  return Math.round((toMs - fromMs) / DAY_MS)
}

export function shiftMonth(year: number, month: number, deltaMonths: number): { year: number; month: number } {
  const shifted = new Date(Date.UTC(year, month - 1 + deltaMonths, 1))
  return {
    year: shifted.getUTCFullYear(),
    month: shifted.getUTCMonth() + 1,
  }
}

export function formatMonthHeading(year: number, month: number): string {
  return MONTH_HEADING_FORMATTER.format(new Date(Date.UTC(year, month - 1, 1)))
}

export function formatAccessibleDay(iso: string): string {
  const parts = parseIsoDayParts(iso)
  if (!parts) return iso
  const formatted = ACCESSIBLE_DAY_FORMATTER.format(new Date(Date.UTC(parts.year, parts.month - 1, parts.day)))
  return `${formatted} (${iso})`
}

/** Build a 6-week Monday-first calendar grid for the given UTC year and 1-based month. */
export function buildMonthCalendarGrid(year: number, month: number): CalendarCell[] {
  const firstOfMonth = new Date(Date.UTC(year, month - 1, 1))
  // Convert Sunday=0..Saturday=6 into Monday=0..Sunday=6.
  const leadingDays = (firstOfMonth.getUTCDay() + 6) % 7
  const gridStartMs = firstOfMonth.getTime() - leadingDays * DAY_MS

  return Array.from({ length: 42 }, (_, index) => {
    const cellDate = new Date(gridStartMs + index * DAY_MS)
    const cellYear = cellDate.getUTCFullYear()
    const cellMonth = cellDate.getUTCMonth() + 1
    const dayOfMonth = cellDate.getUTCDate()
    return {
      iso: formatIsoDay(cellYear, cellMonth, dayOfMonth),
      dayOfMonth,
      inCurrentMonth: cellYear === year && cellMonth === month,
    }
  })
}

export function formatRangeValidationError(validation: Extract<RangeValidation, { valid: false }>): string {
  switch (validation.reason) {
    case 'incomplete_range':
      return 'Select both From and To dates (incomplete_range).'
    case 'invalid_date':
      return 'Enter valid calendar dates (invalid_date).'
    case 'reversed_range':
      return 'To day must be after From day (reversed_range).'
    case 'range_too_large':
      return `Range cannot exceed ${REPORTING_RANGE_LIMIT_DAYS} reporting days (range_too_large).`
  }
}
