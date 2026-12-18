import { X } from 'lucide-react'
import {
  type PropsWithChildren,
  type ReactNode,
  useEffect,
  useId,
  useRef,
} from 'react'
import { createPortal } from 'react-dom'
import { cn } from '../utils/cn'

type DialogProps = PropsWithChildren<{
  open: boolean
  onClose: () => void
  title: string
  description?: string
  footer?: ReactNode
  className?: string
  placement?: 'center' | 'right'
  closeLabel?: string
}>

export function Dialog({
  open,
  onClose,
  title,
  description,
  footer,
  className,
  placement = 'center',
  closeLabel = 'Close',
  children,
}: DialogProps) {
  const titleId = useId()
  const descriptionId = useId()
  const dialogRef = useRef<HTMLDivElement>(null)
  const onCloseRef = useRef(onClose)
  onCloseRef.current = onClose

  useEffect(() => {
    if (!open) return

    const opener = document.activeElement instanceof HTMLElement
      ? document.activeElement
      : null

    const focusable = () => Array.from(
      dialogRef.current?.querySelectorAll<HTMLElement>(
        'a[href], button:not([disabled]), summary, input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
      ) ?? [],
    )

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault()
        onCloseRef.current()
      }
      if (event.key === 'Tab') {
        const items = focusable()
        if (items.length === 0) {
          event.preventDefault()
          dialogRef.current?.focus()
          return
        }
        const first = items[0]
        const last = items[items.length - 1]
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault()
          last.focus()
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault()
          first.focus()
        }
      }
    }

    const previousOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    window.addEventListener('keydown', handleKeyDown)
    ;(focusable()[0] ?? dialogRef.current)?.focus({ preventScroll: true })

    return () => {
      document.body.style.overflow = previousOverflow
      window.removeEventListener('keydown', handleKeyDown)
      opener?.focus()
    }
  }, [open])

  if (!open) return null

  return createPortal(
    <div className={cn('fixed inset-0 z-[100] grid p-4', placement === 'right' ? 'justify-items-end p-0' : 'place-items-center')}>
      <button
        type="button"
        aria-label="Close dialog"
        className="absolute inset-0 bg-black/35 backdrop-blur-sm"
        onClick={onClose}
      />

      <div
        ref={dialogRef}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={description ? descriptionId : undefined}
        className={cn(
          'relative z-10 flex w-full max-w-lg flex-col overflow-hidden rounded-card border border-app-border bg-app-surface shadow-card',
          placement === 'center' && 'max-h-[calc(100dvh-2rem)]',
          placement === 'right' && 'min-h-0 h-full max-h-dvh max-w-xl rounded-none border-y-0 border-r-0 shadow-2xl',
          className,
        )}
      >
        <div
          className={cn(
            'flex shrink-0 items-start justify-between gap-4 border-b border-app-border/60',
            placement === 'right' ? 'px-4 pb-4 pt-4 sm:px-6 sm:pt-6' : 'px-6 pb-4 pt-6 md:px-7 md:pt-7',
          )}
        >
          <h2
            id={titleId}
            className="font-heavy text-xl font-bold tracking-tight text-app-text text-balance"
          >
            {title}
          </h2>

          <button
            type="button"
            onClick={onClose}
            aria-label={closeLabel}
            className="grid h-9 w-9 shrink-0 place-items-center rounded-button text-app-muted transition-[background-color,color,transform] hover:bg-app-surface-muted hover:text-app-text focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action active:scale-[0.96]"
          >
            <X size={17} />
          </button>
        </div>

        <div
          className={cn(
            'min-h-0 flex-1 overflow-y-auto overscroll-contain [scrollbar-gutter:stable]',
            placement === 'right' ? 'px-4 py-4 sm:px-6 sm:py-5' : 'px-6 py-5 md:px-7 md:py-6',
          )}
        >
          {description ? (
            <p
              id={descriptionId}
              className="mb-4 text-xs leading-5 text-app-muted"
            >
              {description}
            </p>
          ) : null}

          {children}
        </div>

        {footer ? (
          <div
            className={cn(
              'flex shrink-0 flex-wrap justify-end gap-3 border-t border-app-border',
              placement === 'right' ? 'px-4 py-4 sm:px-6' : 'px-6 py-4 md:px-7 md:py-5',
            )}
          >
            {footer}
          </div>
        ) : null}
      </div>
    </div>,
    document.body,
  )
}
