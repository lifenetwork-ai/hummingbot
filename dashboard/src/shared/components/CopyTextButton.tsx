import { useState } from 'react'
import { Check, ClipboardCopy } from 'lucide-react'
import { notify } from '../../core/feedback/notify'
import { cn } from '../utils/cn'

export interface CopyTextButtonProps {
  getText: () => string
  label?: string
  copiedLabel?: string
  toastMessage?: string
  size?: 'xs' | 'sm' | 'md'
  variant?: 'secondary' | 'ghost'
  className?: string
}

export function CopyTextButton({
  getText,
  label = 'Copy Incident Bundle',
  copiedLabel = 'Copied',
  toastMessage = 'Incident bundle copied to clipboard',
  size = 'xs',
  variant = 'secondary',
  className,
}: CopyTextButtonProps) {
  const [copied, setCopied] = useState(false)

  const handleCopy = async () => {
    const text = getText()
    if (!text) return

    let success = false
    try {
      if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text)
        success = true
      }
    } catch {
      // Fallback below when clipboard API is unavailable
    }

    if (!success) {
      try {
        const textArea = document.createElement('textarea')
        textArea.value = text
        textArea.style.position = 'fixed'
        textArea.style.left = '-999999px'
        textArea.style.top = '-999999px'
        document.body.appendChild(textArea)
        textArea.focus()
        textArea.select()
        success = document.execCommand('copy')
        document.body.removeChild(textArea)
      } catch {
        success = false
      }
    }

    if (success) {
      setCopied(true)
      notify.success(toastMessage, { duration: 2200 })
      setTimeout(() => setCopied(false), 1800)
    } else {
      notify.error('Could not copy to clipboard')
    }
  }

  return (
    <button
      type="button"
      onClick={handleCopy}
      className={cn(
        'inline-flex items-center justify-center gap-1.5 rounded-button font-semibold transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action',
        size === 'xs'
          ? 'h-7 px-2.5 text-xs'
          : size === 'md'
            ? 'h-11 gap-2 px-5 text-sm'
            : 'h-8 px-3 text-xs',
        variant === 'secondary'
          ? 'border border-app-border bg-app-surface text-app-text shadow-sm hover:bg-app-surface-muted'
          : 'text-app-action hover:bg-app-action/10',
        copied && 'border-app-success/40 bg-app-success/10 text-app-success',
        className,
      )}
    >
      {copied ? (
        <Check size={size === 'md' ? 15 : 13} className="shrink-0" aria-hidden="true" />
      ) : (
        <ClipboardCopy size={size === 'md' ? 15 : 13} className="shrink-0" aria-hidden="true" />
      )}
      <span>{copied ? copiedLabel : label}</span>
    </button>
  )
}
