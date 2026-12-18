import { useId, useState } from 'react'
import { Link } from '@tanstack/react-router'
import { ArrowUpRight, BarChart3, ChevronDown, LayoutList, RefreshCw, TrendingDown, TrendingUp } from 'lucide-react'
import type { ReadResponse } from '../../core/api/admin'
import { Badge } from '../../shared/components/Badge'
import { Dialog } from '../../shared/components/Dialog'
import { cn } from '../../shared/utils/cn'
import { formatQuantityForDisplay } from './formatNumbers'
import type { Source } from './model'
import { parseAmount } from './parseAmount'
import { BalanceChangesTab, type BalanceChangesScope } from './BalanceChangesTab'
import { AllocationBar } from './visuals/AllocationBar'

type Props = {
  open: boolean
  onClose: () => void
  source: Source<ReadResponse<'getBalances'>>
  onRefresh: () => unknown
  changesScope?: BalanceChangesScope
}

type BalanceItem = ReadResponse<'getBalances'>['accounts'][number]['balances'][number]

function computeBalanceMetrics(balance: BalanceItem) {
  const cashBal = parseAmount(balance.cash_balance) ?? 0
  const availCash = parseAmount(balance.available_cash) ?? 0
  const frozenCash = Math.max(0, cashBal - availCash)
  const cashAvailRatio = cashBal > 0 ? availCash / cashBal : 0
  const cashFrozenRatio = cashBal > 0 ? frozenCash / cashBal : 0

  const eq = parseAmount(balance.equity) ?? 0
  const availEq = parseAmount(balance.available_equity) ?? 0
  const usedMargin = Math.max(0, eq - availEq)
  const eqAvailRatio = eq > 0 ? availEq / eq : 0
  const eqMarginRatio = eq > 0 ? usedMargin / eq : 0

  const hasPnl = balance.equity !== null && balance.cash_balance !== null
  const pnl = hasPnl ? eq - cashBal : null

  return {
    cashBal,
    availCash,
    frozenCash,
    cashAvailRatio,
    cashFrozenRatio,
    hasCashAvailability: balance.cash_balance !== null && balance.available_cash !== null,
    eq,
    availEq,
    usedMargin,
    eqAvailRatio,
    eqMarginRatio,
    hasEquityAvailability: balance.equity !== null && balance.available_equity !== null,
    hasPnl,
    pnl,
  }
}

export function AccountBalancesPanel({ open, onClose, source, onRefresh, changesScope }: Props) {
  const [viewMode, setViewMode] = useState<'visual' | 'table' | 'changes'>('table')
  const viewId = useId()
  return (
    <Dialog
      open={open}
      onClose={onClose}
      placement="right"
      className="sm:max-w-5xl"
      title="Account balances"
      description="Balances in each currency’s native units."
    >
      <div className="flex flex-wrap border-b border-app-border" role="tablist" aria-label="Balance view tabs">
        {([
          ['table', 'Table', LayoutList],
          ['visual', 'Visual bars', BarChart3],
          ['changes', 'Balance changes', TrendingUp],
        ] as const).map(([mode, label, Icon], index, tabs) => (
          <button
            key={mode}
            id={`${viewId}-${mode}`}
            type="button"
            role="tab"
            aria-selected={viewMode === mode}
            aria-controls={`${viewId}-panel`}
            tabIndex={viewMode === mode ? 0 : -1}
            onClick={() => setViewMode(mode)}
            onKeyDown={(event) => {
              const navigation: Record<string, number | undefined> = {
                ArrowRight: (index + 1) % tabs.length, ArrowLeft: (index + tabs.length - 1) % tabs.length,
                Home: 0, End: tabs.length - 1,
              }
              const next = navigation[event.key]
              if (next === undefined) return
              event.preventDefault()
              const nextMode = tabs[next][0]
              setViewMode(nextMode)
              document.getElementById(`${viewId}-${nextMode}`)?.focus()
            }}
            className={cn(
              'inline-flex items-center gap-2 whitespace-nowrap border-b-2 px-4 py-2 text-xs font-bold transition-colors',
              viewMode === mode ? 'border-app-action text-app-action' : 'border-transparent text-app-muted hover:border-app-border hover:text-app-text',
            )}
          >
            <Icon size={15} aria-hidden="true" />
            {label}
          </button>
        ))}
      </div>
      <div id={`${viewId}-panel`} role="tabpanel" aria-labelledby={`${viewId}-${viewMode}`}>
        {viewMode === 'changes'
          ? open && <BalanceChangesTab scope={changesScope} />
          : <BalanceSnapshot source={source} onRefresh={onRefresh} viewMode={viewMode} onClose={onClose} />}
      </div>
    </Dialog>
  )
}

function formatSnapshotTime(iso?: string | null): string | null {
  if (!iso) return null
  const ms = Date.parse(iso)
  return Number.isFinite(ms)
    ? new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'medium' }).format(new Date(ms))
    : iso
}

function BalanceSnapshot({ source, onRefresh, viewMode, onClose }: Pick<Props, 'source' | 'onRefresh' | 'onClose'> & { viewMode: 'visual' | 'table' }) {
  const accounts = source.data?.accounts ?? []
  const formattedSnapshot = formatSnapshotTime(source.data?.server_time)
  return (
    <>
      {/* Top Snapshot / Refresh inline trigger */}
      <div className="mt-3 flex flex-wrap items-center justify-between gap-3 text-xs text-app-muted">
        <button
          type="button"
          aria-label={source.refreshing ? 'Refreshing…' : 'Refresh'}
          disabled={source.refreshing}
          onClick={() => { void onRefresh() }}
          className="inline-flex min-h-8 items-center gap-2 rounded-sm text-xs text-app-muted transition-colors hover:text-app-action disabled:opacity-60 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-app-action"
          title={source.data?.server_time ? `Click to refresh balances snapshot (${source.data.server_time})` : 'Click to refresh balances snapshot'}
        >
          <RefreshCw size={13} className={cn(source.refreshing && 'animate-spin text-app-action')} aria-hidden="true" />
          <span>
            {source.refreshing
              ? 'Refreshing snapshot…'
              : formattedSnapshot
                ? `Snapshot: ${formattedSnapshot}`
                : 'Snapshot time unavailable (click to refresh)'}
          </span>
        </button>
      </div>

      {source.phase === 'loading' && !source.data && <p role="status" className="mt-4 text-sm text-app-muted">Loading balances…</p>}
      {source.phase === 'error' && <p role="alert" className="mt-4 text-sm text-app-danger">Unable to refresh balances. {source.data ? 'Showing the last snapshot.' : 'Try refreshing again.'}</p>}
      {source.data && !source.data.owner_available && <p role="status" className="mt-4 text-sm text-app-muted">Balance source unavailable. Snapshot is unverified.</p>}
      {source.phase === 'ready' && accounts.length === 0 && <p className="mt-4 text-sm text-app-muted">No account balances reported.</p>}

      <div className="mt-5 space-y-8">
        {accounts.map((account, index) => {
          return (
            <section key={`${account.account_id ?? 'unknown'}-${index}`} aria-label={`Account ${account.account_id ?? 'unverified'}`}>
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2 text-xs">
                <h3 className="break-all text-base font-bold text-app-text">Account {account.account_id ?? 'unverified'}</h3>
                <span className="rounded-pill bg-app-surface-muted px-2 py-1 text-app-muted">{account.environment}</span>
              </div>
              {!account.identity_verified && <p className="mb-3 text-xs text-app-muted">Account identity unverified</p>}

              {account.balances.length === 0 && <p className="text-sm text-app-muted">No currencies reported.</p>}

              {/* VISUAL BARS VIEW (Default) */}
              {account.balances.length > 0 && viewMode === 'visual' && (
                <div className="space-y-3.5">
                  {account.balances.map((balance) => {
                    const stale = source.phase !== 'ready' || !source.data?.owner_available || balance.stale || !balance.present_in_latest_snapshot
                    const m = computeBalanceMetrics(balance)
                    const cashSegments = [
                      { key: 'avail', fraction: m.cashAvailRatio, label: `Available: ${formatQuantityForDisplay(balance.available_cash)}`, colorClass: 'bg-app-success' },
                      { key: 'frozen', fraction: m.cashFrozenRatio, label: `Cash less available: ${formatQuantityForDisplay(String(m.frozenCash))}`, colorClass: 'bg-app-warning', hatched: true },
                    ]
                    const equitySegments = [
                      { key: 'availEq', fraction: m.eqAvailRatio, label: `Available equity: ${formatQuantityForDisplay(balance.available_equity)}`, colorClass: 'bg-app-action' },
                      { key: 'margin', fraction: m.eqMarginRatio, label: `Equity less available: ${formatQuantityForDisplay(String(m.usedMargin))}`, colorClass: 'bg-app-accent', hatched: true },
                    ]

                    return (
                      <div key={`${balance.connector}-${balance.currency}`} className="rounded-card border border-app-border bg-app-surface p-4">
                        <div className="mb-2.5 flex flex-wrap items-center justify-between gap-2 border-b border-app-border/40 pb-2">
                          <div className="flex items-center gap-2">
                            <span className="font-mono text-sm font-bold text-app-text">{balance.currency}</span>
                            <span className="rounded-pill bg-app-surface-muted px-2 py-0.5 text-2xs font-medium text-app-muted">{balance.connector}</span>
                            {stale && <Badge size="sm" tone="warning">Stale / unverified</Badge>}
                          </div>
                          {m.hasPnl && m.pnl !== null && Math.abs(m.pnl) > 0.00001 && (
                            <Badge tone={m.pnl >= 0 ? 'success' : 'danger'} className="gap-1 font-mono">
                              {m.pnl >= 0 ? <TrendingUp size={12} aria-hidden="true" /> : <TrendingDown size={12} aria-hidden="true" />}
                              {m.pnl >= 0 ? '+' : ''}{formatQuantityForDisplay(String(m.pnl))} PnL
                            </Badge>
                          )}
                        </div>

                        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                          {/* Cash Pool */}
                          <div className="rounded-button border border-app-border/60 bg-app-surface-muted/20 p-2.5">
                            <div className="mb-1 flex items-baseline justify-between text-xs">
                              <span className="font-semibold text-app-text">Cash Balance</span>
                              <span className="font-mono font-bold text-app-text">{formatQuantityForDisplay(balance.cash_balance) ?? '—'}</span>
                            </div>
                            {balance.cash_balance === null ? <p className="mt-1 text-xs text-app-muted">Cash balance unavailable</p> : m.cashBal > 0 && m.hasCashAvailability ? (
                              <AllocationBar
                                segments={cashSegments}
                                className="mt-1.5"
                                aria-label={`Cash allocation for ${balance.currency}`}
                              />
                            ) : m.cashBal > 0 ? <p className="mt-1 text-xs text-app-muted">Available cash detail unavailable</p> : (
                              <p className="mt-1 text-xs text-app-muted">No cash balance recorded</p>
                            )}
                          </div>

                          {/* Equity Pool */}
                          <div className="rounded-button border border-app-border/60 bg-app-surface-muted/20 p-2.5">
                            <div className="mb-1 flex items-baseline justify-between text-xs">
                              <span className="font-semibold text-app-text">Total Equity</span>
                              <span className="font-mono font-bold text-app-text">{formatQuantityForDisplay(balance.equity) ?? '—'}</span>
                            </div>
                            {balance.equity === null ? <p className="mt-1 text-xs text-app-muted">Equity unavailable</p> : m.eq > 0 && m.hasEquityAvailability ? (
                              <AllocationBar
                                segments={equitySegments}
                                className="mt-1.5"
                                aria-label={`Equity allocation for ${balance.currency}`}
                              />
                            ) : m.eq > 0 ? <p className="mt-1 text-xs text-app-muted">Available equity detail unavailable</p> : (
                              <p className="mt-1 text-xs text-app-muted">No equity / derivative balance recorded</p>
                            )}
                          </div>
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}

              {/* TABLE VIEW */}
              {account.balances.length > 0 && viewMode === 'table' && (
                <div
                  className="overflow-x-auto rounded-button border border-app-border focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
                  role="region"
                  aria-label={`Currency balances for ${account.account_id ?? 'unverified account'}`}
                >
                  <table className="w-full min-w-[760px] text-xs">
                    <caption className="sr-only">Balances in native currency units</caption>
                    <thead className="bg-app-surface-muted text-app-muted">
                      <tr>
                        {['Asset', 'Cash balance', 'Available cash', 'Equity', 'Available equity'].map((label, colIndex) => (
                          <th
                            key={label}
                            scope="col"
                            className={`whitespace-nowrap px-3 py-3 font-medium ${colIndex === 0 ? 'text-left' : 'text-right'}`}
                          >
                            {label}
                          </th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {account.balances.map((balance) => {
                        const stale = source.phase !== 'ready' || !source.data?.owner_available || balance.stale || !balance.present_in_latest_snapshot
                        const metrics = computeBalanceMetrics(balance)

                        return (
                          <tr key={`${balance.connector}-${balance.currency}`} className="border-t border-app-border align-top">
                            <th scope="row" aria-label={balance.currency} className="px-3 py-4 text-left font-semibold">
                              <div className="flex items-center gap-1.5">
                                <span>{balance.currency}</span>
                                {metrics.hasPnl && metrics.pnl !== null && Math.abs(metrics.pnl) > 0.00001 && (
                                  <span
                                    className={cn(
                                      'rounded-pill px-1.5 py-0.5 text-2xs font-mono font-medium',
                                      metrics.pnl >= 0 ? 'bg-app-success/15 text-app-success' : 'bg-app-danger/15 text-app-danger',
                                    )}
                                    title={`Unrealized PnL: ${metrics.pnl >= 0 ? '+' : ''}${metrics.pnl}`}
                                  >
                                    {metrics.pnl >= 0 ? '+' : ''}{formatQuantityForDisplay(String(metrics.pnl))} PnL
                                  </span>
                                )}
                              </div>
                              {stale && <span className="mt-1 block whitespace-nowrap text-2xs font-normal text-app-muted">Stale / unverified</span>}
                            </th>
                            {[balance.cash_balance, balance.available_cash, balance.equity, balance.available_equity].map((value, cellIndex) => (
                              <td key={cellIndex} className="whitespace-nowrap px-3 py-4 text-right font-mono tabular-nums">
                                {formatQuantityForDisplay(value) ?? '—'}
                              </td>
                            ))}
                          </tr>
                        )
                      })}
                    </tbody>
                  </table>
                </div>
              )}

              {/* OBSERVATION METADATA (Collapsible Details) */}
              <details className="group mt-3.5 rounded-button border border-app-border/70 bg-app-surface-muted/20 p-2.5 text-xs">
                <summary className="flex cursor-pointer list-none items-center justify-between font-medium text-app-muted hover:text-app-text [&::-webkit-details-marker]:hidden">
                  <span>Observation &amp; sync details ({account.balances.length} items)</span>
                  <ChevronDown size={14} className="text-app-muted transition-transform group-open:rotate-180" aria-hidden="true" />
                </summary>
                <ul className="mt-2.5 space-y-1.5 border-t border-app-border/40 pt-2 text-2xs leading-relaxed text-app-muted" aria-label="Balance observation details">
                  {account.balances.map((balance) => (
                    <li key={`${balance.connector}-${balance.currency}`} className="break-words">
                      <span className="font-semibold text-app-text">{balance.currency}</span> · Observed at: {balance.observed_at ?? '—'} · Connector: {balance.connector ?? '—'} · Source: {balance.source ?? '—'} · In latest snapshot: {balance.present_in_latest_snapshot ? 'Yes' : 'No'}
                    </li>
                  ))}
                </ul>
              </details>
            </section>
          )
        })}
        <div className="mt-4 flex flex-wrap items-center justify-between gap-2 border-t border-app-border/80 pt-3 text-xs">
          <span className="text-app-muted">Track historical balance changes &amp; PnL over time:</span>
          <Link
            to="/statistics"
            onClick={onClose}
            className="inline-flex items-center gap-1 font-semibold text-app-action hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-app-action rounded-xs"
            aria-label="Open Daily Balances Chart in Statistics"
          >
            <span>Daily Balances Chart</span>
            <ArrowUpRight size={12} />
          </Link>
        </div>
      </div>
    </>
  )
}
