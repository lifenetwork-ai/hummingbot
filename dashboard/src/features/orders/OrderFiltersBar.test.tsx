import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { OrderFiltersBar } from './OrderFiltersBar'

describe('OrderFiltersBar', () => {
  it('offers market and state filters for recorded orders', () => {
    const onFiltersChange = vi.fn()
    render(
      <OrderFiltersBar
        filters={{ market: 'all', state: 'all' }}
        onFiltersChange={onFiltersChange}
      />
    )

    const marketSelect = screen.getByRole('combobox', { name: 'Market' })
    expect(marketSelect).toHaveValue('all')
    fireEvent.change(marketSelect, { target: { value: 'spot' } })
    expect(onFiltersChange).toHaveBeenCalledWith({ market: 'spot', state: 'all' })

    const stateSelect = screen.getByRole('combobox', { name: 'Recorded state' })
    expect(stateSelect).toBeInTheDocument()
    expect(stateSelect).toHaveValue('all')

    fireEvent.change(stateSelect, { target: { value: 'open' } })
    expect(onFiltersChange).toHaveBeenCalledWith({ market: 'all', state: 'open' })
  })

  it('clears the market without changing the hidden recorded state', () => {
    const onFiltersChange = vi.fn()
    render(<OrderFiltersBar filters={{ market: 'spot', state: 'closed' }} showState={false} onFiltersChange={onFiltersChange} />)

    expect(screen.queryByRole('combobox', { name: 'Recorded state' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Clear filters' }))
    expect(onFiltersChange).toHaveBeenCalledWith({ market: 'all', state: 'closed' })
  })
})
