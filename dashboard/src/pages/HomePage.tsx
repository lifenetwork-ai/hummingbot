import { AccountBalancesPanel } from '../features/overview/AccountBalancesPanel'
import { useCallback, useState } from 'react'
import { useNavigate } from '@tanstack/react-router'
import { useOverviewController } from '../features/overview/useOverviewController'
import { useOperationalContext } from '../features/operational-context/useOperationalContext'
import { LiveAutomaticRecoveryCard } from '../features/overview/AutomaticRecoveryCard'
import { CapitalRiskCard, RiskLimitsList } from '../features/overview/CapitalRiskCard'
import { DataSourceErrorBanner } from '../features/overview/DataSourceErrorBanner'
import { CurrentOperation } from '../features/overview/CurrentOperation'
import { QuoteDetailsDialog } from '../features/overview/QuoteDetailsDialog'
import { LiquidityVerdictCard, type DetailMode } from '../features/overview/LiquidityVerdictCard'
import { MandateBar } from '../features/overview/MandateBar'
import { NoSessionNotice } from '../features/overview/NoSessionNotice'
import { OperatorAttentionBanner } from '../features/overview/OperatorAttentionBanner'
import { LiveOperationalDiagnosticsCard } from '../features/overview/OperationalDiagnosticsCard'
import { OverviewKpiStripV2 } from '../features/overview/OverviewKpiStripV2'
import { ProfileExplorerDialog } from '../features/overview/ProfileExplorerDialog'
import { RiskGuardsCard } from '../features/overview/RiskGuardsCard'
import { deriveDecision } from '../features/overview/deriveDecision'
import { deriveCapitalRisk, deriveLiquidity, deriveMandate } from '../features/overview/supplement'
import { Dialog } from '../shared/components/Dialog'
import { MotionPage } from '../shared/motion/MotionPage'

export function HomePage() {
  const [balancesOpen, setBalancesOpen] = useState(false)
  const closeBalances = useCallback(() => setBalancesOpen(false), [])
  const [riskGuardsOpen, setRiskGuardsOpen] = useState(false)
  const closeRiskGuards = useCallback(() => setRiskGuardsOpen(false), [])
  const [profileExplorerOpen, setProfileExplorerOpen] = useState(false)
  const closeProfileExplorer = useCallback(() => setProfileExplorerOpen(false), [])

  const [quoteMarket, setQuoteMarket] = useState<string | null>(null)
  const closeQuoteDetails = useCallback(() => setQuoteMarket(null), [])

  const navigate = useNavigate()
  const context = useOperationalContext()
  // Chế độ xem theo role: read = Foundation (chỉ verdict/chi phí/hành động),
  // write/admin = Operator (thấy thêm chi tiết kỹ thuật). Không có toggle thủ công.
  const mode: DetailMode = context.identity?.role === 'admin' || context.identity?.role === 'write' ? 'operator' : 'foundation'
  const model = useOverviewController(context)
  const { status, balances, liquidity, positions } = model
  const statusData = status.data
  const balanceAccount = statusData?.overview?.account_scope

  const handleBannerAction = (action: string) => {
    if (action === 'check_recovery' && context.identity?.permissions.manage_recovery) {
      void navigate({ to: '/admin', search: { tab: 'recovery' } })
    } else if (action === 'start' && context.actions?.start.allowed) {
      void navigate({ to: '/session' })
    }
  }

  // Supplement views — một nguồn dữ liệu duy nhất cho mọi block
  const supplement = model.overviewSupplement
  const mandate = deriveMandate(model, supplement)
  const liquidityMarkets = deriveLiquidity(model, supplement)
  const capital = deriveCapitalRisk(model, supplement)
  const inventoryIssue = deriveDecision(liquidityMarkets, capital).issues.find((issue) => issue.area === 'Inventory')
  const selectedMarket = liquidityMarkets.find((market) => market.market === quoteMarket) ?? null
  const selectedSnapshot = model.markets.find((market) => market.market === quoteMarket)
  const nextAction = statusData?.recovery?.halted && statusData.recovery.next_action !== 'wait'
    ? statusData.recovery.next_action : model.task.operator?.next_action
  const canFollowAction = nextAction === 'check_recovery' ? context.identity?.permissions.manage_recovery === true
    : nextAction === 'start' && context.actions?.start.allowed === true
  const operator = model.task.operator
  const hasSideDiagnosis = model.markets.some((market) => market.observation === 'fresh' &&
    market.sides.some((side) => side.orderCount === 0 && side.diagnosis?.next_action))
  const routineQuoteGuidance = operator?.state === 'running' && operator.next_action === 'monitor' &&
    (operator.label === 'Orders working' || (operator.label === 'Orders working on one side' && hasSideDiagnosis))
  const showOperatorGuidance = statusData?.recovery?.halted || (operator && !routineQuoteGuidance)

  // Anchor LIFE cho ProfileExplorer (session anchors từ /status)
  const anchors = statusData?.observed_session?.anchors ?? statusData?.session?.anchors ?? null
  const firstAnchor = anchors ? Object.values(anchors)[0] : undefined
  const anchorLifeNum = firstAnchor ? Number(firstAnchor.life) : null

  const spreadTargetForExplorer = liquidityMarkets.find((m) => m.spreadTargetBps !== null)?.spreadTargetBps ?? null

  return (
    <MotionPage>
      <div className="mx-auto w-full max-w-[1536px] space-y-4 px-4 pb-16 pt-4 sm:space-y-5 sm:px-6 sm:pt-6 md:px-8 lg:px-10">
        <DataSourceErrorBanner
          className="space-y-4 sm:space-y-5"
          sources={[
            { name: 'Runtime status', phase: status.phase, error: status.error, data: status.data, refreshing: status.refreshing, retry: context.refreshStatus },
            { name: 'Liquidity', phase: liquidity.phase, error: liquidity.error, data: liquidity.data, refreshing: liquidity.refreshing, retry: model.refreshLiquidity },
            { name: 'Balances', phase: balances.phase, error: balances.error, data: balances.data, refreshing: balances.refreshing, retry: context.refreshBalances },
            { name: 'Positions', phase: positions.phase, error: positions.error, data: positions.data, refreshing: positions.refreshing, retry: model.refreshPositions },
          ]}
        />
        <CurrentOperation
          status={mandate.operationalStatus}
          markets={model.markets}
          observedAt={model.observation.liquidityObservedAt}
          onQuoteDetails={setQuoteMarket}
          guidance={showOperatorGuidance ? (
            <OperatorAttentionBanner
              operator={model.task.operator}
              recovery={statusData?.recovery}
              observation={model.observation.status}
              onAction={canFollowAction ? handleBannerAction : undefined}
              className="mt-4"
            />
          ) : undefined}
        />
        <NoSessionNotice status={statusData} />
        <LiveAutomaticRecoveryCard status={statusData} fresh={model.statusFresh} />

        {/* Vùng 2 — nhiệm vụ hiện tại */}
        <MandateBar
          view={mandate}
          guards={capital.guardsSummary}
          onOpenProfileExplorer={() => setProfileExplorerOpen(true)}
          compact
        />

        {/* Vùng 3 — thanh khoản và mức đạt mục tiêu: verdict theo market + vì sao chưa đạt */}
        <section id="working-orders" className="scroll-mt-24 space-y-3" aria-labelledby="overview-working-orders-heading">
          <h2 id="overview-working-orders-heading" className="text-base font-bold text-app-text">Liquidity &amp; working orders</h2>
          {liquidityMarkets.length > 0
            ? <LiquidityVerdictCard markets={liquidityMarkets} mode={mode} />
            : <p className="text-sm text-app-muted">No market quote observations available.</p>}
        </section>

        <OverviewKpiStripV2 liquidity={liquidityMarkets} capital={capital} accounts={model.accounts} onViewBalances={() => setBalancesOpen(true)} />
        <AccountBalancesPanel open={balancesOpen} onClose={closeBalances} source={balances} onRefresh={context.refreshBalances}
          changesScope={{
            accountId: balanceAccount?.identity_verified ? balanceAccount.account_ids[0] : undefined,
            environment: balanceAccount?.environment ?? undefined,
            sessionId: statusData?.session?.id,
            revision: statusData?.process_identity?.revision ?? undefined,
          }} />

        {/* Vùng 4 — vốn và rủi ro */}
        <section aria-label="Capital, balances and risk limits">
          {inventoryIssue && <p className="mb-3 text-sm font-medium text-app-warning">{inventoryIssue.detail}</p>}
          <CapitalRiskCard view={capital} mode={mode} onOpenRiskGuards={() => setRiskGuardsOpen(true)} />
        </section>

        {/* Service phase/incidents, perpetual reduction, Spot BUY terminal verification */}
        <LiveOperationalDiagnosticsCard
          status={statusData}
          fresh={model.statusFresh}
          processDiagnostics={model.processDiagnostics}
        />
      </div>

      <Dialog
        open={riskGuardsOpen}
        onClose={closeRiskGuards}
        title="Capital Protection"
        description="Independent status observations for each risk policy."
        placement="right"
        className="max-w-xl"
      >
        <RiskGuardsCard
          status={statusData}
          risk={model.risk}
          marketPolicies={model.risk.marketPolicies}
          positions={model.positionMarkets}
          observation={model.observation.risk}
          isLoading={status.phase === 'loading'}
          ruleLimits={<RiskLimitsList limits={mandate.riskLimits} />}
        />
      </Dialog>

      <QuoteDetailsDialog
        open={quoteMarket !== null}
        onClose={closeQuoteDetails}
        market={selectedMarket}
        orders={selectedSnapshot?.workingOrders ?? null}
        observedAt={selectedSnapshot?.observation === 'fresh' ? model.observation.liquidityObservedAt : null}
      />

      <ProfileExplorerDialog
        open={profileExplorerOpen}
        onClose={closeProfileExplorer}
        activeProfileId={mandate.profileId}
        anchorLife={anchorLifeNum !== null && Number.isFinite(anchorLifeNum) && anchorLifeNum > 0 ? anchorLifeNum : null}
        spreadBps={spreadTargetForExplorer}
      />
    </MotionPage>
  )
}
