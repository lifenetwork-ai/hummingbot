import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { Badge } from './Badge'

describe('Badge', () => {
  it('renders neutral and md size by default', () => {
    render(<Badge>Status</Badge>)
    const badge = screen.getByText('Status')
    expect(badge).toHaveClass('text-app-muted', 'text-xs')
  })

  it('supports compact sm size', () => {
    render(<Badge size="sm" tone="brand">Compact</Badge>)
    const badge = screen.getByText('Compact')
    expect(badge).toHaveClass('text-2xs', 'text-app-action')
  })

  it.each(['brand', 'success', 'danger', 'warning'] as const)('renders %s semantic tone', (tone) => {
    render(<Badge tone={tone} className="extra">Status</Badge>)
    expect(screen.getByText('Status')).toHaveClass(`text-app-${tone === 'brand' ? 'action' : tone}`, 'extra')
  })
})
