import { createRootRoute, createRoute, createRouter } from '@tanstack/react-router'
import { AuthenticatedWorkspace } from './AuthenticatedWorkspace'
import { safeRedirect } from './redirect'
import { LoginPage } from '../pages/LoginPage'
import { AppShell } from './AppShell'
import { HomePage } from '../pages/HomePage'
import { SessionPage } from '../pages/SessionPage'
import { OrdersPage } from '../pages/OrdersPage'
import { ActivityPage } from '../pages/ActivityPage'
import { DailyStatisticsPage } from '../pages/DailyStatisticsPage'
import { AdminPage } from '../pages/AdminPage'
import { UIKitPage } from '../pages/UIKitPage'
import { NotFoundPage } from '../pages/NotFoundPage'

const rootRoute = createRootRoute({ component: AppShell })

const protectedRoute = createRoute({ getParentRoute: () => rootRoute, id: 'protected', component: AuthenticatedWorkspace })
const loginRoute = createRoute({ getParentRoute: () => rootRoute, path: '/login', validateSearch: (search: Record<string, unknown>) => ({ redirect: safeRedirect(search.redirect) }), component: LoginPage })

const homeRoute = createRoute({
  getParentRoute: () => protectedRoute,
  path: '/',
  validateSearch: (search: Record<string, unknown>): { panel?: 'risk' } => ({
    panel: search.panel === 'risk' ? 'risk' : undefined,
  }),
  component: HomePage,
})

const sessionRoute = createRoute({
  getParentRoute: () => protectedRoute,
  path: '/session',
  component: SessionPage,
})

const ordersRoute = createRoute({
  getParentRoute: () => protectedRoute,
  path: '/orders',
  component: OrdersPage,
  validateSearch: (search: Record<string, unknown>): {
    tab?: 'working' | 'recorded' | 'fills'
    market?: 'all' | 'spot' | 'perpetual'
    state?: 'all' | 'open' | 'closed'
  } => ({
    tab: search.tab === 'working' || search.tab === 'recorded' || search.tab === 'fills' ? search.tab : undefined,
    market: search.market === 'all' || search.market === 'spot' || search.market === 'perpetual' ? search.market : undefined,
    state: search.state === 'all' || search.state === 'open' || search.state === 'closed' ? search.state : undefined,
  }),
})

const activityRoute = createRoute({
  getParentRoute: () => protectedRoute,
  path: '/activity',
  component: ActivityPage,
  validateSearch: (search: Record<string, unknown>): { tab?: 'reconciliation' | 'events' | 'commands' | 'audit'; session_id?: string } => ({
    tab: search.tab === 'reconciliation' || search.tab === 'events' || search.tab === 'commands' || search.tab === 'audit' ? search.tab : undefined,
    session_id: search.tab === 'events' && typeof search.session_id === 'string'
      && search.session_id.length > 0 && search.session_id.length <= 128 && !/[^A-Za-z0-9_-]/.test(search.session_id)
      ? search.session_id : undefined,
  }),
})

const statisticsRoute = createRoute({
  getParentRoute: () => protectedRoute,
  path: '/statistics',
  component: DailyStatisticsPage,
})

const adminRoute = createRoute({
  getParentRoute: () => protectedRoute,
  path: '/admin',
  component: AdminPage,
  validateSearch: (search: Record<string, unknown>): { tab?: 'connections' | 'recovery' | 'accounts' | 'audit' } => ({ tab: search.tab === 'connections' || search.tab === 'recovery' || search.tab === 'accounts' || search.tab === 'audit' ? search.tab : undefined }),
})

const uiKitRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/ui-kit',
  component: UIKitPage,
})

const routeTree = rootRoute.addChildren([
  loginRoute,
  uiKitRoute,
  protectedRoute.addChildren([
    homeRoute,
    sessionRoute,
    ordersRoute,
    activityRoute,
    statisticsRoute,
    adminRoute,
  ]),
])

export const router = createRouter({
  routeTree,
  defaultPreload: 'intent',
  defaultNotFoundComponent: NotFoundPage,
})

if (typeof window !== 'undefined') {
  window.addEventListener('lifeai:navigate-capital-protection', () => {
    void router.navigate({ to: '/', search: { panel: 'risk' } })
  })
}

declare module '@tanstack/react-router' {
  interface Register {
    router: typeof router
  }
}
