import type { HTMLAttributes, PropsWithChildren } from 'react'
import { cn } from '../utils/cn'

export type BadgeSize = 'sm' | 'md'

export type BadgeProps = PropsWithChildren<HTMLAttributes<HTMLSpanElement> & {
  tone?: 'neutral' | 'brand' | 'success' | 'danger' | 'warning'
  size?: BadgeSize
  className?: string
}>

const styles = {
  neutral: 'border-app-border bg-app-surface-muted text-app-muted',
  brand: 'border-app-action/25 bg-app-action/10 text-app-action',
  success: 'border-app-success/25 bg-app-success/10 text-app-success',
  danger: 'border-app-danger/25 bg-app-danger/10 text-app-danger',
  warning: 'border-app-warning/25 bg-app-warning/10 text-app-warning',
} as const

const sizes: Record<BadgeSize, string> = {
  sm: 'px-2 py-0.5 text-2xs',
  md: 'px-3 py-1 text-xs',
}

export function Badge({ tone = 'neutral', size = 'md', className, children, ...rest }: BadgeProps) {
  return (
    <span className={cn('inline-flex items-center rounded-pill border font-semibold', sizes[size], styles[tone], className)} {...rest}>
      {children}
    </span>
  )
}
