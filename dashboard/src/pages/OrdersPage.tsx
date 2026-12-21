import { useEffect, useState } from 'react'
import { Link, useNavigate, useSearch } from '@tanstack/react-router'
import { useOrderDetail, useOrders, useFills } from '../features/history/useHistoryQueries'
import { FillsTable } from '../features/orders/FillsTable'
import { OrderDetailDrawer } from '../features/orders/OrderDetailDrawer'
import { OrderFiltersBar, type OrderFilters } from '../features/orders/OrderFiltersBar'
import { RecordedOrdersTable } from '../features/orders/RecordedOrdersTable'
import { WorkingOrdersTable } from '../features/orders/WorkingOrdersTable'
import { ReconciliationAlertStrip } from '../features/reconciliation/ReconciliationAlertStrip'
import { GlossaryTooltip } from '../shared/components/GlossaryTooltip'
import { MotionPage } from '../shared/motion/MotionPage'
import { cn } from '../shared/utils/cn'

export type OrdersTab = 'working' | 'recorded' | 'fills'

const orderTabs: { id: OrdersTab; label: string }[] = [
  { id: 'working', label: 'Open orders in bot data' },
  { id: 'recorded', label: 'Recorded order history' },
  { id: 'fills', label: 'Fill history' },
]

export function OrdersPage() {
  const search = useSearch({ strict: false })
  const navigate = useNavigate()
  const urlTab: OrdersTab = search.tab === 'recorded' || search.tab === 'fills' ? search.tab : 'working'
  const urlMarket: OrderFilters['market'] = search.market === 'spot' || search.market === 'perpetual' ? search.market : 'all'
  const urlState: OrderFilters['state'] = search.state === 'open' || search.state === 'closed' ? search.state : 'all'

  const [activeTab, setActiveTab] = useState<OrdersTab>(urlTab)
  const [filters, setFilters] = useState<OrderFilters>({ market: urlMarket, state: urlState })
  const [selectedOrderId, setSelectedOrderId] = useState<string | null>(null)

  useEffect(() => { setActiveTab(urlTab) }, [urlTab])
  useEffect(() => { setFilters({ market: urlMarket, state: urlState }) }, [urlMarket, urlState])

  const syncUrl = (nextTab: OrdersTab, nextFilters: OrderFilters) => {
    void navigate({
      to: '/orders',
      replace: true,
      search: {
        tab: nextTab === 'working' ? undefined : nextTab,
        market: nextFilters.market === 'all' ? undefined : nextFilters.market,
        state: nextTab === 'recorded' && nextFilters.state !== 'all' ? nextFilters.state : undefined,
      },
    })
  }

  const handleSelectTab = (nextTab: OrdersTab) => {
    setSelectedOrderId(null)
    setActiveTab(nextTab)
    syncUrl(nextTab, filters)
  }

  const handleFiltersChange = (nextFilters: OrderFilters) => {
    setSelectedOrderId(null)
    setFilters(nextFilters)
    syncUrl(activeTab, nextFilters)
  }

  const ordersQuery = useOrders({ query: {
    market: filters.market,
    state: filters.state,
    limit: 50,
  } }, activeTab === 'recorded')
  const workingOrdersQuery = useOrders({ query: { market: filters.market, state: 'open', limit: 50 } }, activeTab === 'working')

  const fillsQuery = useFills({ query: { market: filters.market, limit: 50 } }, activeTab === 'fills')
  const detailQuery = useOrderDetail(selectedOrderId ?? undefined, 50)
  const linkedFillsQuery = useFills({ query: { order_id: selectedOrderId ?? undefined, limit: 50 } }, Boolean(selectedOrderId))

  const orders = ordersQuery.data?.pages.flatMap((page) => page.items) ?? []
  const workingOrders = workingOrdersQuery.data?.pages.flatMap((page) => page.items) ?? []
  const fills = fillsQuery.data?.pages.flatMap((page) => page.items) ?? []
  const linkedFills = linkedFillsQuery.data?.pages.flatMap((page) => page.items) ?? []
  const selectedOrder = orders.find((order) => order.id === selectedOrderId) ?? workingOrders.find((order) => order.id === selectedOrderId) ?? null

  return (
    <MotionPage>
      <div className="mx-auto w-full max-w-[1536px] px-4 pb-16 pt-4 sm:px-6 sm:pt-6 md:px-8 lg:px-10">
        <h1 className="mb-5 font-heavy text-2xl font-bold tracking-tight text-app-text md:text-3xl">Orders &amp; fills</h1>

        <div className="mb-4 space-y-4">
          <div className="flex flex-wrap gap-x-4 border-b border-app-border" role="group" aria-label="Orders views">
            {orderTabs.map(({ id, label }) => (
              <button
                key={id}
                type="button"
                aria-pressed={activeTab === id}
                onClick={() => handleSelectTab(id)}
                className={cn(
                  'min-h-11 border-b-2 px-1 text-left text-sm font-semibold focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action sm:px-2',
                  activeTab === id
                    ? 'border-app-action text-app-action'
                    : 'border-transparent text-app-muted hover:text-app-text',
                )}
              >
                {label}
              </button>
            ))}
          </div>

          <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1 text-sm">
            <p className="inline-flex max-w-prose flex-wrap items-center gap-1.5 text-app-muted">
              <span>
                {activeTab === 'fills'
                  ? 'Source: fills recorded by the bot.'
                  : 'Source: bot order records (recorded_fills_only). An open record can differ from the exchange’s current state.'}
              </span>
              <GlossaryTooltip term="recorded_fills_only" />
            </p>
            {activeTab === 'working' && (
              <Link to="/" hash="working-orders" className="rounded-sm font-semibold text-app-action underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action">
                View current working orders in Overview
              </Link>
            )}
          </div>

          <ReconciliationAlertStrip active alwaysShowOnOrders />

          <OrderFiltersBar
            filters={filters}
            showState={activeTab === 'recorded'}
            onFiltersChange={handleFiltersChange}
          />
        </div>

        {/* Tab Views */}
        {activeTab === 'working' && (
          <WorkingOrdersTable
            orders={workingOrders}
            isLoading={workingOrdersQuery.isLoading}
            error={workingOrdersQuery.error}
            nextCursor={workingOrdersQuery.hasNextPage}
            isFetchingNextPage={workingOrdersQuery.isFetchingNextPage}
            onNextPage={() => void workingOrdersQuery.fetchNextPage()}
            onSelectOrder={(order) => setSelectedOrderId(order.id)}
          />
        )}

        {activeTab === 'recorded' && (
          <RecordedOrdersTable
            orders={orders}
            nextCursor={ordersQuery.hasNextPage}
            isFetchingNextPage={ordersQuery.isFetchingNextPage}
            error={ordersQuery.error}
            isLoading={ordersQuery.isLoading}
            onNextPage={() => void ordersQuery.fetchNextPage()}
            onSelectOrder={(order) => setSelectedOrderId(order.id)}
          />
        )}

        {activeTab === 'fills' && (
          <FillsTable
            fills={fills}
            nextCursor={fillsQuery.hasNextPage}
            isFetchingNextPage={fillsQuery.isFetchingNextPage}
            error={fillsQuery.error}
            onNextPage={() => void fillsQuery.fetchNextPage()}
            isLoading={fillsQuery.isLoading}
          />
        )}

        {/* Order Detail Drawer */}
        <OrderDetailDrawer
          open={Boolean(selectedOrder)}
          onClose={() => setSelectedOrderId(null)}
          order={selectedOrder}
          detail={detailQuery.data}
          isDetailLoading={detailQuery.isLoading}
          detailError={detailQuery.error}
          fills={linkedFills}
          fillsLoading={linkedFillsQuery.isLoading}
          fillsError={linkedFillsQuery.error}
          fillsHasNextPage={linkedFillsQuery.hasNextPage}
          fillsFetchingNextPage={linkedFillsQuery.isFetchingNextPage}
          onNextFillsPage={() => void linkedFillsQuery.fetchNextPage()}
        />
      </div>
    </MotionPage>
  )
}
