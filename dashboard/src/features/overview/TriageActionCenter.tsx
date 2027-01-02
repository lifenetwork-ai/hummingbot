import { useState } from 'react'
import { Link } from '@tanstack/react-router'
import {
  AlertCircle,
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  ShieldAlert,
  ShieldCheck,
  Wrench,
} from 'lucide-react'
import type { components } from '../../core/api/schema'
import { Badge } from '../../shared/components/Badge'
import { CopyTextButton } from '../../shared/components/CopyTextButton'
import { Dialog } from '../../shared/components/Dialog'
import { Surface } from '../../shared/components/Surface'
import { cn } from '../../shared/utils/cn'
import { buildIncidentBundle } from '../../shared/utils/incidentBundle'
import type { OverviewModel } from './model'
import type { CapitalRiskView, LiquidityMarketView, MandateView } from './supplement'
import {
  deriveTriageFinding,
  type TriageFinding,
  type TriageReconciliationSummary,
  type TriageSeverity,
} from './triage'

export interface TriageActionCenterProps {
  statusData?: components['schemas']['StatusResponseOutput'] | null
  model: OverviewModel
  mandate: MandateView
  liquidityMarkets: LiquidityMarketView[]
  capital: CapitalRiskView
  finding?: TriageFinding
  botId?: string | null
  environment?: string | null
  exchangeAccountId?: string | null
  reconciliation?: TriageReconciliationSummary | null
  onOpenRiskGuards: () => void
  reconciliationAction?: React.ReactNode
}

const SEVERITY_CONFIG: Record<
  TriageSeverity,
  {
    label: string
    badgeTone: 'success' | 'warning' | 'danger'
    borderClass: string
    iconBgClass: string
    Icon: typeof CheckCircle2
  }
> = {
  normal: {
    label: 'Normal',
    badgeTone: 'success',
    borderClass: 'border-app-success/30 bg-app-success/5',
    iconBgClass: 'bg-app-success/15 text-app-success',
    Icon: CheckCircle2,
  },
  watch: {
    label: 'Watch',
    badgeTone: 'warning',
    borderClass: 'border-app-warning/35 bg-app-warning/5',
    iconBgClass: 'bg-app-warning/15 text-app-warning',
    Icon: AlertTriangle,
  },
  action: {
    label: 'Action needed',
    badgeTone: 'danger',
    borderClass: 'border-app-danger/40 bg-app-danger/5',
    iconBgClass: 'bg-app-danger/15 text-app-danger',
    Icon: ShieldAlert,
  },
  escalate: {
    label: 'Escalate',
    badgeTone: 'danger',
    borderClass: 'border-app-danger/55 bg-app-danger/10',
    iconBgClass: 'bg-app-danger/20 text-app-danger',
    Icon: AlertCircle,
  },
}

/**
 * Compact 1-row alert bar on Overview ("alert first, click for details").
 * Keeps the main viewport calm and scannable while exposing full Layer 1 guidance
 * and Layer 2 technical diagnostics inside a slide-over drawer on click.
 */
export function TriageActionCenter({
  statusData,
  model,
  mandate,
  liquidityMarkets,
  capital,
  finding: providedFinding,
  botId,
  environment,
  exchangeAccountId,
  reconciliation,
  onOpenRiskGuards,
  reconciliationAction,
}: TriageActionCenterProps) {
  const [detailsOpen, setDetailsOpen] = useState(false)

  const finding =
    providedFinding ??
    deriveTriageFinding({
      statusData,
      model,
      mandate,
      liquidityMarkets,
      capital,
      reconciliation,
    })
  const cfg = SEVERITY_CONFIG[finding.severity]
  const SeverityIcon = cfg.Icon

  const staleSignals: string[] = []
  for (const p of capital.positions) {
    if (p.stale) {
      staleSignals.push(
        `Perp position ${p.pair} ${p.side} ${p.amount} is STALE (last observed: ${p.observedAt ?? 'unknown'})`,
      )
    }
  }
  const staleBalanceAssets = Array.from(
    new Set(
      model.accounts
        .flatMap((a) => a.balances)
        .filter((b) => b.observation === 'stale' || b.stale || b.present_in_latest_snapshot === false)
        .map((b) => b.currency.toUpperCase()),
    ),
  )
  if (staleBalanceAssets.length > 0) {
    staleSignals.push(`Balances stale or missing from latest snapshot: ${staleBalanceAssets.join(', ')}`)
  }

  // Build concise pill titles for the collapsed 1-row alert strip
  const compactChips: string[] = []
  for (const b of finding.blockers) {
    compactChips.push(b.label)
  }
  if (
    reconciliation &&
    (reconciliation.state === 'unavailable' ||
      reconciliation.state === 'mismatch' ||
      reconciliation.state === 'incomplete' ||
      reconciliation.isOverdue)
  ) {
    compactChips.push(
      `${reconciliation.previousState ? 'Previous session · ' : ''}Reconciliation ${reconciliation.state ?? 'overdue'}${reconciliation.overdueLabel ? ` (${reconciliation.overdueLabel})` : ''}`,
    )
  }
  if (capital.positions.some((p) => p.stale)) {
    compactChips.push('Stale Perp position')
  }
  if (staleBalanceAssets.length > 0) {
    compactChips.push(`Stale balance (${staleBalanceAssets.join(', ')})`)
  }
  const uniqueChips = Array.from(new Set(compactChips))

  const getBundleText = () =>
    buildIncidentBundle({
      screenContext: 'Overview Action Center',
      botId,
      environment,
      exchangeAccountId,
      sessionId: statusData?.session?.id ?? statusData?.observed_session?.id ?? null,
      profileId: mandate.profileId,
      marketMode: mandate.marketMode,
      controlVersion: statusData?.control_version ?? null,
      operationalStatus: mandate.operationalStatus,
      blockers: finding.blockers,
      reconciliation: reconciliation
        ? {
            state: reconciliation.state,
            finishedAt: reconciliation.finishedAt,
            reasons: reconciliation.reasons,
          }
        : null,
      staleSignals,
    })

  const isNormal = finding.severity === 'normal'

  return (
    <>
      {/* Stable 1-row summary bar — keeps DOM/focus stable across poll severity changes */}
      <Surface
        aria-label="Operational alerts summary"
        className={cn('border px-3.5 py-2.5 transition-colors', cfg.borderClass)}
      >
        <div className="flex flex-wrap items-center justify-between gap-2.5">
          {isNormal ? (
            <div className="flex min-w-0 flex-1 items-center gap-2">
              <SeverityIcon size={15} className="shrink-0 text-app-success" aria-hidden="true" />
              <Badge tone={cfg.badgeTone} size="sm">{cfg.label}</Badge>
              <p className="truncate text-xs text-app-muted">{finding.what}</p>
            </div>
          ) : (
            <button
              type="button"
              onClick={() => setDetailsOpen(true)}
              className="flex min-w-0 flex-1 flex-wrap items-center gap-2 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action rounded-sm"
            >
              <span className={cn('flex h-6 w-6 shrink-0 items-center justify-center rounded-full', cfg.iconBgClass)}>
                <SeverityIcon size={14} aria-hidden="true" />
              </span>
              <Badge tone={cfg.badgeTone} size="sm">
                {cfg.label}
                {uniqueChips.length > 0 ? ` · ${uniqueChips.length}` : ''}
              </Badge>
              <span className="min-w-0 truncate text-xs font-medium text-app-text">
                {uniqueChips.length > 0 ? uniqueChips.join(' · ') : finding.what}
              </span>
            </button>
          )}

          <div className="flex min-w-0 flex-wrap items-center gap-2">
            {reconciliation?.previousState && reconciliation.state === 'not_checked' && (
              <span className="text-xs text-app-muted">Current session not checked · Previous session {reconciliation.previousState}</span>
            )}
            {reconciliationAction}
            {isNormal ? (
              <CopyTextButton getText={getBundleText} label="Copy Snapshot" toastMessage="Status snapshot copied" />
            ) : (
              <>
                <button
                  type="button"
                  onClick={() => setDetailsOpen(true)}
                  className="inline-flex h-8 items-center gap-1 rounded-button border border-app-border bg-app-surface px-3 text-xs font-semibold text-app-text shadow-sm transition-colors hover:bg-app-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
                >
                  <span>View details</span>
                  <ChevronRight size={13} aria-hidden="true" />
                </button>
              </>
            )}
          </div>
        </div>
      </Surface>

      {/* Slide-over details drawer stays mounted across poll severity transitions so it never auto-closes */}
      <Dialog
        open={detailsOpen}
        onClose={() => setDetailsOpen(false)}
        title="Situation Summary & Next Steps"
        description="Plain-English impact assessment, recommended steps, and technical diagnostics."
        placement="right"
        className="max-w-xl"
      >
        <div className="space-y-4">
          {/* Headline */}
          <div className={cn('rounded-card border p-3.5', cfg.borderClass)}>
            <div className="flex flex-wrap items-center gap-2">
              <Badge tone={cfg.badgeTone} size="sm">{cfg.label}</Badge>
              {uniqueChips.map((chip) => (
                <span
                  key={chip}
                  className="rounded-pill border border-app-border/70 bg-app-surface px-2 py-0.5 text-2xs font-medium text-app-text"
                >
                  {chip}
                </span>
              ))}
            </div>
            <p className="mt-2 text-xs leading-relaxed text-app-text">{finding.what}</p>
          </div>

          {/* Quick Actions */}
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => {
                setDetailsOpen(false)
                onOpenRiskGuards()
              }}
              className="inline-flex h-8 items-center gap-1.5 rounded-button border border-app-border bg-app-surface px-3 text-xs font-semibold text-app-text shadow-sm transition-colors hover:bg-app-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
            >
              <ShieldCheck size={13} aria-hidden="true" />
              <span>Inspect Capital Protection</span>
            </button>
            <Link
              to="/session"
              onClick={() => setDetailsOpen(false)}
              className="inline-flex h-8 items-center gap-1.5 rounded-button border border-app-border bg-app-surface px-3 text-xs font-semibold text-app-text shadow-sm transition-colors hover:bg-app-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
            >
              <span>Switch / Stop Session</span>
            </Link>
            {reconciliationAction}
            <CopyTextButton getText={getBundleText} size="sm" />
          </div>

          {/* Layer 1 Guidance */}
          <div className="space-y-3">
            <div className="rounded-button border border-app-border/60 bg-app-bg p-3">
              <p className="text-2xs font-bold uppercase tracking-wider text-app-muted">Impact on funds &amp; liquidity</p>
              <p className="mt-1.5 text-xs leading-relaxed text-app-text">{finding.impact}</p>
            </div>

            <div className="rounded-button border border-app-border/60 bg-app-bg p-3">
              <p className="text-2xs font-bold uppercase tracking-wider text-app-action">What to do next</p>
              <ol className="mt-1.5 list-decimal space-y-1 pl-4 text-xs leading-relaxed text-app-text">
                {finding.steps.map((step, idx) => (
                  <li key={idx}>{step}</li>
                ))}
              </ol>
            </div>

            {finding.doNot.length > 0 && (
              <div className="rounded-button border border-app-danger/30 bg-app-danger/5 p-3">
                <p className="text-2xs font-bold uppercase tracking-wider text-app-danger">Do NOT do</p>
                <ul className="mt-1.5 list-disc space-y-1 pl-4 text-xs leading-relaxed text-app-text">
                  {finding.doNot.map((item, idx) => (
                    <li key={idx}>{item}</li>
                  ))}
                </ul>
              </div>
            )}
          </div>

          {/* Layer 2: Collapsed Technical Details for Engineering / Admin */}
          <details className="group rounded-button border border-app-border/60 bg-app-surface-muted/30 px-3 py-2 text-xs">
            <summary className="flex cursor-pointer list-none items-center justify-between gap-2 font-semibold text-app-muted hover:text-app-text focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action">
              <span className="inline-flex items-center gap-1.5">
                <Wrench size={12} aria-hidden="true" />
                <span>Technical details (for Engineering)</span>
              </span>
              <ChevronDown size={14} className="transition-transform group-open:rotate-180" aria-hidden="true" />
            </summary>
            <dl className="mt-2.5 grid grid-cols-1 gap-x-4 gap-y-1.5 border-t border-app-border/50 pt-2.5 font-mono text-2xs sm:grid-cols-2">
              <div>
                <dt className="text-app-muted">Session ID</dt>
                <dd className="break-all text-app-text">{statusData?.session?.id ?? '—'}</dd>
              </div>
              <div>
                <dt className="text-app-muted">Control Version</dt>
                <dd className="text-app-text">
                  {statusData?.control_version !== undefined ? `v${statusData.control_version}` : '—'}
                </dd>
              </div>
              <div className="sm:col-span-2">
                <dt className="text-app-muted">Profile / Mode</dt>
                <dd className="text-app-text">
                  {mandate.profileId ?? '—'} · {mandate.marketMode}
                </dd>
              </div>
              {finding.blockers.length > 0 && (
                <div className="sm:col-span-2">
                  <dt className="text-app-muted">Raw blocker codes</dt>
                  <dd className="break-words text-app-text">
                    {finding.blockers
                      .map((b) => `${b.label}: ${b.technicalCode ?? b.detail}`)
                      .join(' | ')}
                  </dd>
                </div>
              )}
              {reconciliation && (
                <div className="sm:col-span-2">
                  <dt className="text-app-muted">Reconciliation</dt>
                  <dd className="break-words text-app-text">
                    state={reconciliation.state ?? 'unknown'} · finished_at={reconciliation.finishedAt ?? 'never'}
                    {reconciliation.reasons.length > 0 ? ` · reasons=${reconciliation.reasons.join(',')}` : ''}
                  </dd>
                </div>
              )}
              {staleSignals.length > 0 && (
                <div className="sm:col-span-2">
                  <dt className="text-app-muted">Stale signals</dt>
                  <dd className="break-words text-app-text">{staleSignals.join(' | ')}</dd>
                </div>
              )}
            </dl>
          </details>
        </div>
      </Dialog>
    </>
  )
}
