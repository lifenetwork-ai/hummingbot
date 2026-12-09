import { Select } from '../../shared/components/Select'

export interface OrderFilters {
  market: 'all' | 'spot' | 'perpetual'
  state: 'all' | 'open' | 'closed'
}

export interface OrderFiltersBarProps {
  filters: OrderFilters
  showState?: boolean
  onFiltersChange: (nextFilters: OrderFilters) => void
}

export function OrderFiltersBar({ filters, showState = true, onFiltersChange }: OrderFiltersBarProps) {
  const hasFilters = filters.market !== 'all' || (showState && filters.state !== 'all')

  return (
    <div className="flex flex-wrap items-end gap-3">
      <Select
        sizeVariant="sm"
        label="Market"
        value={filters.market}
        onChange={(event) => onFiltersChange({ ...filters, market: event.target.value as OrderFilters['market'] })}
        options={[
          { value: 'all', label: 'All markets' },
          { value: 'spot', label: 'Spot' },
          { value: 'perpetual', label: 'Perpetual' },
        ]}
        containerClassName="w-auto"
      />
      {showState && (
        <Select
          sizeVariant="sm"
          label="Recorded state"
          value={filters.state}
          onChange={(event) => onFiltersChange({ ...filters, state: event.target.value as OrderFilters['state'] })}
          options={[
            { value: 'all', label: 'All states' },
            { value: 'open', label: 'Open in bot data' },
            { value: 'closed', label: 'Closed in bot data' },
          ]}
          containerClassName="w-auto"
        />
      )}
      {hasFilters && (
        <button
          type="button"
          onClick={() => onFiltersChange({ market: 'all', state: showState ? 'all' : filters.state })}
          className="min-h-9 rounded-button px-1.5 text-xs font-semibold text-app-action hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
        >
          Clear filters
        </button>
      )}
    </div>
  )
}
