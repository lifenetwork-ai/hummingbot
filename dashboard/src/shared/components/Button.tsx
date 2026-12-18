import { forwardRef, type ButtonHTMLAttributes, type PropsWithChildren } from 'react'
import { buttonClassName, type ButtonSize, type ButtonVariant } from './buttonClassName'

export type ButtonProps = PropsWithChildren<
  ButtonHTMLAttributes<HTMLButtonElement> & {
    variant?: ButtonVariant
    size?: ButtonSize
  }
>

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  { variant = 'primary', size = 'md', className, children, type = 'button', ...props },
  ref,
) {
  return (
    <button
      ref={ref}
      type={type}
      className={buttonClassName(variant, className, size)}
      {...props}
    >
      {children}
    </button>
  )
})
