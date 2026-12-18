import type { ComponentType, MouseEvent, ReactNode } from 'react'
import { AlertCircle, AlertTriangle, CheckCircle2, Info, X } from 'lucide-react'
import { cn } from '../utils/cn'

export type BannerVariant = 'info' | 'warning' | 'error' | 'success'
export type BannerSize = 'md' | 'sm'
export type BannerIcon = ComponentType<{ className?: string; 'aria-hidden'?: boolean | 'true' | 'false' }>

export type BannerAction = {
  label: string
  onClick: (event: MouseEvent<HTMLButtonElement>) => void
}

export type BannerProps = {
  variant?: BannerVariant
  /**
   * Vertical density. Both sizes share identical left padding (`px-4`), icon size (`h-4 w-4`),
   * and icon-to-content gap (`gap-3`) so stacked banners always align horizontally.
   */
  size?: BannerSize
  title?: ReactNode
  description?: ReactNode
  children?: ReactNode
  /** Override the default variant icon, or pass `null` to hide the icon. */
  icon?: BannerIcon | null
  action?: BannerAction | ReactNode
  onDismiss?: () => void
  role?: 'alert' | 'status' | 'note'
  className?: string
}

function isBannerAction(action: BannerAction | ReactNode): action is BannerAction {
  return (
    typeof action === 'object' &&
    action !== null &&
    'label' in action &&
    typeof (action as BannerAction).onClick === 'function'
  )
}

const variantStyles: Record<BannerVariant, {
  container: string
  iconColor: string
  titleColor: string
  descriptionColor: string
  bodyColor: string
  Icon: BannerIcon
}> = {
  info: {
    container: 'border-app-action/25 bg-app-action/10 text-app-action',
    iconColor: 'text-app-action',
    titleColor: 'text-app-text',
    descriptionColor: 'text-app-muted',
    bodyColor: 'text-app-text',
    Icon: Info,
  },
  warning: {
    container: 'border-app-warning/25 bg-app-warning/10 text-app-warning',
    iconColor: 'text-app-warning',
    titleColor: 'text-app-text',
    descriptionColor: 'text-app-muted',
    bodyColor: 'text-app-text',
    Icon: AlertTriangle,
  },
  error: {
    container: 'border-app-danger/25 bg-app-danger/10 text-app-danger',
    iconColor: 'text-app-danger',
    titleColor: 'text-app-danger',
    descriptionColor: 'text-app-danger/80',
    bodyColor: 'text-app-danger',
    Icon: AlertCircle,
  },
  success: {
    container: 'border-app-success/25 bg-app-success/10 text-app-success',
    iconColor: 'text-app-success',
    titleColor: 'text-app-text',
    descriptionColor: 'text-app-muted',
    bodyColor: 'text-app-text',
    Icon: CheckCircle2,
  },
}

const sizeStyles: Record<BannerSize, {
  container: string
  contentStack: string
  title: string
  body: string
  actionWrap: string
}> = {
  md: {
    container: 'px-4 py-4 text-sm',
    contentStack: 'space-y-1',
    title: 'font-semibold leading-tight',
    body: 'text-xs leading-relaxed',
    actionWrap: 'pt-2',
  },
  sm: {
    container: 'px-4 py-2.5 text-xs',
    contentStack: 'space-y-0.5',
    title: 'font-semibold leading-snug',
    body: 'text-xs leading-relaxed',
    actionWrap: 'pt-1.5',
  },
}

export function Banner({
  variant = 'info',
  size = 'md',
  title,
  description,
  children,
  icon,
  action,
  onDismiss,
  role,
  className,
}: BannerProps) {
  const { container, iconColor, titleColor, descriptionColor, bodyColor, Icon: DefaultIcon } = variantStyles[variant]
  const density = sizeStyles[size]
  const ResolvedIcon = icon === undefined ? DefaultIcon : icon
  const resolvedRole = role ?? (variant === 'error' ? 'alert' : 'status')

  return (
    <div
      role={resolvedRole}
      className={cn(
        'flex w-full items-start justify-between gap-3 rounded-card border transition-colors',
        density.container,
        container,
        className,
      )}
    >
      <div className="flex min-w-0 flex-1 items-start gap-3">
        {ResolvedIcon && (
          <ResolvedIcon className={cn('mt-0.5 h-4 w-4 shrink-0', iconColor)} aria-hidden="true" />
        )}
        <div className={cn('min-w-0 flex-1', density.contentStack)}>
          {title !== undefined && title !== null && (
            <div className={cn(density.title, titleColor)}>{title}</div>
          )}
          {description !== undefined && description !== null && (
            <div className={cn(density.body, descriptionColor)}>
              {description}
            </div>
          )}
          {children !== undefined && children !== null && (
            <div className={cn(density.body, bodyColor)}>
              {children}
            </div>
          )}
          {action && (
            <div className={density.actionWrap}>
              {isBannerAction(action) ? (
                <button
                  type="button"
                  onClick={action.onClick}
                  className="rounded-button border border-app-border bg-app-surface px-3 py-1.5 text-xs font-semibold text-app-text shadow-sm transition-colors hover:bg-app-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
                >
                  {action.label}
                </button>
              ) : (
                action
              )}
            </div>
          )}
        </div>
      </div>

      {onDismiss && (
        <button
          type="button"
          onClick={onDismiss}
          aria-label="Dismiss banner"
          className="shrink-0 rounded-button p-1 text-app-muted transition-colors hover:bg-app-surface-muted hover:text-app-text focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
        >
          <X className="h-4 w-4" aria-hidden="true" />
        </button>
      )}
    </div>
  )
}
