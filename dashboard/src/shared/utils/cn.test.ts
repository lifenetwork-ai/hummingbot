import { describe, expect, it } from 'vitest'
import { cn } from './cn'

describe('cn', () => {
  it('merges conditional classes and resolves conflicting Tailwind utilities', () => {
    expect(cn('p-2', false, ['p-4', 'text-sm'], { 'font-bold': true })).toBe('p-4 text-sm font-bold')
  })

  it('treats custom text-2xs token as font-size rather than text-color', () => {
    expect(cn('text-2xs', 'text-app-muted')).toBe('text-2xs text-app-muted')
    expect(cn('text-xs', 'text-2xs')).toBe('text-2xs')
    expect(cn('text-2xs', 'text-sm')).toBe('text-sm')
  })
})
