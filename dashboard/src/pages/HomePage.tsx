import { AccountBalancesPanel } from '../features/overview/AccountBalancesPanel'
import { useCallback, useEffect, useMemo, useState } from 'react'
import { useNavigate } from '@tanstack/react-router'
import { useOverviewController } from '../features/overview/useOverviewController'
import { useOperationalContext } from '../features/operational-context/useOperationalContext'
import { LiveAutomaticRecoveryCard } from '../features/overview/AutomaticRecoveryCard'
import { CapitalRiskCard, RiskLimitsList } from '../features/overview/CapitalRiskCard'
import { DataSourceErrorBanner } from '../features/overview/DataSourceErrorBanner'
import { CurrentOperation } from '../features/overview/CurrentOperation'
import { QuoteDetailsDialog } from '../features/overview/QuoteDetailsDialog'
import { LiquidityVerdictCard, type DetailMode } from '../features/overview/LiquidityVerdictCard'
import { NoSessionNotice } from '../features/overview/NoSessionNotice'
import { OperatorAttentionBanner } from '../features/overview/OperatorAttentionBanner'
import { LiveOperationalDiagnosticsCard } from '../features/overview/OperationalDiagnosticsCard'
import { ProfileExplorerDialog } from '../features/overview/ProfileExplorerDialog'
import { RiskGuardsCard } from '../features/overview/RiskGuardsCard'
import { TriageActionCenter } from '../features/overview/TriageActionCenter'
import {
  applyQuoteRecoveryConfirmation,
  createQuoteRecoveryState,
  deriveTriageFinding,
} from '../features/overview/triage'
import { deriveDecision } from '../features/overview/deriveDecision'
import { deriveCapitalRisk, deriveLiquidity, deriveMandate } from '../features/overview/supplement'
import {
  ReconciliationQuickButton,
} from '../features/reconciliation/ReconciliationAlertStrip'
import { useReconciliationQuickAction } from '../features/reconciliation/useReconciliationQuickAction'
import { CopyTextButton } from '../shared/components/CopyTextButton'
import { Dialog } from '../shared/components/Dialog'
import { MotionPage } from '../shared/motion/MotionPage'
import { buildIncidentBundle } from '../shared/utils/incidentBundle'

export function HomePage() {
  const [balancesOpen, setBalancesOpen] = useState(false)
  const closeBalances = useCallback(() => setBalancesOpen(false), [])
  const [riskGuardsOpen, setRiskGuardsOpen] = useState(false)
  const [focusedRiskRuleKey, setFocusedRiskRuleKey] = useState<string | null>(null)
  const openRiskGuards = useCallback((ruleKey?: string) => {
    setFocusedRiskRuleKey(ruleKey ?? null)
    setRiskGuardsOpen(true)
  }, [])
  const closeRiskGuards = useCallback(() => {
    setRiskGuardsOpen(false)
    setFocusedRiskRuleKey(null)
  }, [])
  const [profileExplorerOpen, setProfileExplorerOpen] = useState(false)
  const closeProfileExplorer = useCallback(() => setProfileExplorerOpen(false), [])

  const [quoteMarket, setQuoteMarket] = useState<string | null>(null)
  const closeQuoteDetails = useCallback(() => setQuoteMarket(null), [])

  const navigate = useNavigate()
  const context = useOperationalContext()
  const reconciliationQuick = useReconciliationQuickAction(true)

  useEffect(() => {
    if (typeof window === 'undefined') return
    const params = new URLSearchParams(window.location.search)
    if (params.get('panel') === 'risk') {
      setRiskGuardsOpen(true)
      void navigate({ to: '/', replace: true, search: {} })
    }
  }, [navigate])

  useEffect(() => {
    const handleOpenRisk = () => setRiskGuardsOpen(true)
    window.addEventListener('lifeai:open-capital-protection', handleOpenRisk)
    return () => window.removeEventListener('lifeai:open-capital-protection', handleOpenRisk)
  }, [])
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
  const reconciliationSummary = reconciliationQuick.hasLoaded ? reconciliationQuick.summary : null
  const rawTriageFinding = deriveTriageFinding({
    statusData,
    model,
    mandate,
    liquidityMarkets,
    capital,
    reconciliation: reconciliationSummary,
  })
  const marketsKey = liquidityMarkets.map((m) => `${m.market}:${m.pair ?? ''}`).sort().join(',')
  const recoveryMeta = useMemo(
    () => ({
      botId: statusData?.bot_id ?? null,
      ownerId: statusData?.owner_identity?.revision ?? statusData?.owner_identity?.trading_environment ?? null,
      sessionId: statusData?.observed_session?.id ?? statusData?.session?.id ?? null,
      generation: statusData?.observed_session?.generation ?? statusData?.session?.generation ?? null,
      marketsKey,
      observedAt: model.observation.liquidityObservedAt ?? model.observation.observedAt ?? null,
    }),
    [
      statusData?.bot_id,
      statusData?.owner_identity?.revision,
      statusData?.owner_identity?.trading_environment,
      statusData?.observed_session?.id,
      statusData?.session?.id,
      statusData?.observed_session?.generation,
      statusData?.session?.generation,
      marketsKey,
      model.observation.liquidityObservedAt,
      model.observation.observedAt,
    ],
  )
  const [recoveryState, setRecoveryState] = useState(createQuoteRecoveryState)
  const stabilizedTriage = useMemo(
    () => applyQuoteRecoveryConfirmation(recoveryState, rawTriageFinding, recoveryMeta),
    [recoveryState, rawTriageFinding, recoveryMeta],
  )
  useEffect(() => {
    const next = stabilizedTriage.state
    if (
      next.scopeKey !== recoveryState.scopeKey ||
      next.hadQuoteDeficit !== recoveryState.hadQuoteDeficit ||
      next.verifyingSinceObservedAtMs !== recoveryState.verifyingSinceObservedAtMs ||
      next.lastObservedAtMs !== recoveryState.lastObservedAtMs
    ) {
      setRecoveryState(next)
    }
  }, [stabilizedTriage.state, recoveryState])
  const triageFinding = stabilizedTriage.finding
  const inventoryIssue = deriveDecision(liquidityMarkets, capital).issues.find((issue) => issue.area === 'Inventory')
  const selectedMarket = liquidityMarkets.find((market) => market.market === quoteMarket) ?? null
  const selectedSnapshot = model.markets.find((market) => market.market === quoteMarket)
  const ordersByMarket = useMemo(
    () => Object.fromEntries(model.markets.map((m) => [m.market, m.workingOrders])),
    [model.markets],
  )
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

  const [manualRefreshing, setManualRefreshing] = useState(false)
  const handleRefreshOverview = useCallback(() => {
    setManualRefreshing(true)
    void Promise.allSettled([
      context.refreshStatus(),
      model.refreshLiquidity(),
      context.refreshBalances(),
      model.refreshPositions(),
    ]).finally(() => {
      setManualRefreshing(false)
    })
  }, [context, model])

  const handleOpenOrdersForMarket = useCallback((market: 'spot' | 'perpetual') => {
    void navigate({ to: '/orders', search: { tab: 'working', market } })
  }, [navigate])

  // Anchor LIFE cho ProfileExplorer (session anchors từ /status)
  const anchors = statusData?.observed_session?.anchors ?? statusData?.session?.anchors ?? null
  const firstAnchor = anchors ? Object.values(anchors)[0] : undefined
  const anchorLifeNum = firstAnchor ? Number(firstAnchor.life) : null

  const spreadTargetForExplorer = liquidityMarkets.find((m) => m.spreadTargetBps !== null)?.spreadTargetBps ?? null

  const getCapitalProtectionBundle = () =>
    buildIncidentBundle({
      screenContext: 'Capital Protection Drawer',
      botId: statusData?.bot_id ?? null,
      environment: balanceAccount?.environment ?? null,
      exchangeAccountId: balanceAccount?.account_ids?.[0] ?? null,
      sessionId: statusData?.session?.id ?? statusData?.observed_session?.id ?? null,
      profileId: mandate.profileId,
      marketMode: mandate.marketMode,
      controlVersion: statusData?.control_version ?? null,
      operationalStatus: mandate.operationalStatus,
      blockers: triageFinding.blockers,
      reconciliation: reconciliationQuick.hasLoaded
        ? {
            state: reconciliationQuick.summary.state,
            finishedAt: reconciliationQuick.summary.finishedAt,
            reasons: reconciliationQuick.summary.reasons,
          }
        : null,
    })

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

        {/* Compact 1-row alert bar (click to open full details & guidance drawer) */}
        <TriageActionCenter
          statusData={statusData}
          model={model}
          mandate={mandate}
          liquidityMarkets={liquidityMarkets}
          capital={capital}
          finding={triageFinding}
          botId={statusData?.bot_id ?? null}
          environment={balanceAccount?.environment ?? null}
          exchangeAccountId={balanceAccount?.account_ids?.[0] ?? null}
          reconciliation={reconciliationSummary}
          onOpenRiskGuards={() => openRiskGuards()}
          reconciliationAction={
            reconciliationQuick.available && (reconciliationQuick.summary.needsAttention || reconciliationQuick.summary.previousState) ? (
              <ReconciliationQuickButton active compact />
            ) : undefined
          }
        />

        {/* Zone 1 — Unified Command & Mandate Strip */}
        <CurrentOperation
          status={mandate.operationalStatus}
          markets={model.markets}
          observedAt={model.observation.liquidityObservedAt}
          statusObservation={model.observation.status}
          mandate={mandate}
          guards={capital.guardsSummary}
          onQuoteDetails={setQuoteMarket}
          onOpenProfileExplorer={() => setProfileExplorerOpen(true)}
          onOpenRiskGuards={() => openRiskGuards()}
          onRefresh={handleRefreshOverview}
          refreshing={manualRefreshing}
          guidance={showOperatorGuidance ? (
            <OperatorAttentionBanner
              operator={model.task.operator}
              recovery={statusData?.recovery}
              observation={model.observation.status}
              onAction={canFollowAction ? handleBannerAction : undefined}
              className="mt-3"
            />
          ) : undefined}
        />

        <NoSessionNotice status={statusData} />
        <LiveAutomaticRecoveryCard status={statusData} fresh={model.statusFresh} />

        {/* Zone 2 — Visual-First Liquidity & Working Orders */}
        <section id="working-orders" className="scroll-mt-24 space-y-3" aria-labelledby="overview-working-orders-heading">
          <h2 id="overview-working-orders-heading" className="text-base font-bold text-app-text">Liquidity &amp; working orders</h2>
          {liquidityMarkets.length > 0 ? (
            <LiquidityVerdictCard
              markets={liquidityMarkets}
              mode={mode}
              ordersByMarket={ordersByMarket}
              onQuoteDetails={setQuoteMarket}
              perpetualBuyPaused={capital.guardsSummary.perpetualBuyPaused}
            />
          ) : (
            <p className="text-sm text-app-muted">No market quote observations available.</p>
          )}
        </section>

        {/* Zone 3 — Visual Capital, Inventory & Risk Limits (3-Column Bento) */}
        <section aria-labelledby="overview-capital-risk-heading" className="space-y-3">
          <h2 id="overview-capital-risk-heading" className="text-base font-bold text-app-text">Capital, inventory &amp; risk limits</h2>
          {inventoryIssue && <p className="text-sm font-medium text-app-warning">{inventoryIssue.detail}</p>}
          <CapitalRiskCard
            view={capital}
            mode={mode}
            accounts={model.accounts}
            riskLimits={mandate.riskLimits}
            activeMarketMode={mandate.activeMarketMode}
            onOpenRiskGuards={openRiskGuards}
            onViewBalances={() => setBalancesOpen(true)}
          />
        </section>

        <AccountBalancesPanel
          open={balancesOpen}
          onClose={closeBalances}
          source={balances}
          onRefresh={context.refreshBalances}
          changesScope={{
            accountId: balanceAccount?.identity_verified ? balanceAccount.account_ids[0] : undefined,
            environment: balanceAccount?.environment ?? undefined,
            sessionId: statusData?.session?.id,
            revision: statusData?.process_identity?.revision ?? undefined,
          }}
        />

        {/* Zone 4 — Collapsed Troubleshooting & Service Health */}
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
        className="max-w-2xl"
      >
        <RiskGuardsCard
          status={statusData}
          risk={model.risk}
          marketPolicies={model.risk.marketPolicies}
          positions={model.positionMarkets}
          observation={model.observation.risk}
          isLoading={status.phase === 'loading'}
          ruleLimits={
            <RiskLimitsList
              limits={mandate.riskLimits}
              focusedRuleKey={focusedRiskRuleKey}
              activeMarketMode={mandate.activeMarketMode}
            />
          }
          incidentBundleAction={<CopyTextButton getText={getCapitalProtectionBundle} />}
        />
      </Dialog>

      <QuoteDetailsDialog
        open={quoteMarket !== null}
        onClose={closeQuoteDetails}
        market={selectedMarket}
        orders={selectedSnapshot?.workingOrders ?? null}
        observedAt={selectedSnapshot?.observation === 'fresh' ? model.observation.liquidityObservedAt : null}
        onOpenOrders={handleOpenOrdersForMarket}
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
