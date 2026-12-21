import { AlertTriangle, ChevronRight, ShieldCheck, Wallet } from 'lucide-react'
import { Badge } from '../../shared/components/Badge'
import { formatAssetAmount } from '../../shared/utils/formatters'
import { useAssetRibbonController } from './useAssetRibbonController'

export function AssetRibbon() {
  const model = useAssetRibbonController()

  const handleOpenRisk = () => {
    if (typeof window === 'undefined') return
    if (window.location.pathname === '/') {
      window.dispatchEvent(new CustomEvent('lifeai:open-capital-protection'))
    } else {
      window.dispatchEvent(new CustomEvent('lifeai:navigate-capital-protection'))
    }
  }

  return <aside aria-label="Persistent asset balances and positions ribbon" className="sticky top-[76px] z-30 border-b border-app-border/80 bg-app-surface/95 backdrop-blur-md shadow-xs">
    <div className="mx-auto flex w-full max-w-[1536px] flex-wrap items-center justify-between gap-2.5 px-4 py-2 text-xs sm:gap-4 sm:px-6 md:px-8 lg:px-10">
      <div className="flex min-w-0 flex-wrap items-center gap-3 sm:gap-6">
        {!model.assetContextAvailable && <span className="text-app-muted">Trading asset context unavailable</span>}
        {(model.accounts.length ? model.accounts : [{ id: null, observation: 'unknown', balances: [] }]).map((account, index) => <div key={account.id ?? index} className="flex min-w-0 flex-wrap items-center gap-2" title={`Account ${account.id ?? 'unverified'} · ${account.observation}`}>
          <Wallet size={13} className="shrink-0 text-app-action" />
          {model.accounts.length > 1 && <span className="max-w-32 truncate text-app-muted">{account.id ?? 'Unknown account'}</span>}
          {account.balances.map(balance => <span key={balance.currency} className="inline-flex items-center gap-2">
            <span className="text-app-muted">Available {balance.currency}:</span><span className="font-mono font-bold" title={balance.available ?? undefined}>{formatAssetAmount(balance.available, balance.currency)}</span>
          </span>)}
          {account.observation !== 'fresh' && <span className="text-2xs text-app-muted">({account.observation})</span>}
        </div>)}
      </div>
      <button
        type="button"
        onClick={handleOpenRisk}
        title={model.blockerHint}
        aria-label={`${model.riskState === 'blocked' ? 'Risk: Blocked' : model.riskState === 'no_reported_blocker' ? 'No reported blockers' : 'Capital guards: Unverified'} — open Capital Protection`}
        className="inline-flex rounded-pill transition-opacity hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-app-action"
      >
        <Badge size="sm" tone={model.riskState === 'blocked' ? 'danger' : 'neutral'} className="inline-flex cursor-pointer items-center gap-1">
          {model.riskState === 'blocked' ? <AlertTriangle size={10} /> : <ShieldCheck size={10} />}
          <span>{model.riskState === 'blocked' ? 'Risk: Blocked' : model.riskState === 'no_reported_blocker' ? 'No reported blockers' : 'Capital guards: Unverified'}</span>
          <ChevronRight size={10} aria-hidden="true" />
        </Badge>
      </button>
    </div>
  </aside>
}
