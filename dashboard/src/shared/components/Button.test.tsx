import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { Button } from './Button'
import { buttonClassName } from './buttonClassName'

describe('Button', () => {
  it('uses button type by default and delegates events', () => {
    const onClick = vi.fn()
    render(<Button onClick={onClick}>Save</Button>)
    const button = screen.getByRole('button', { name: 'Save' })
    expect(button).toHaveAttribute('type', 'button')
    fireEvent.click(button)
    expect(onClick).toHaveBeenCalledOnce()
  })

  it('supports all visual variants, sizes, and custom classes', () => {
    expect(buttonClassName()).toContain('bg-app-action')
    expect(buttonClassName('secondary')).toContain('bg-app-surface')
    expect(buttonClassName('ghost')).toContain('bg-transparent')
    expect(buttonClassName('danger', 'extra')).toContain('extra')
    expect(buttonClassName('secondary', undefined, 'sm')).toContain('text-xs')
    render(<Button variant="danger" size="sm" type="submit" disabled>Delete</Button>)
    expect(screen.getByRole('button', { name: 'Delete' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Delete' })).toHaveClass('text-xs')
    expect(screen.getByRole('button', { name: 'Delete' })).toHaveAttribute('type', 'submit')
  })
})
