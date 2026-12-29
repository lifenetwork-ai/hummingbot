export interface GlossaryEntry {
  title: string
  summary: string
  technicalNote?: string
}

export const GLOSSARY = {
  spot_outflow: {
    title: 'Spot Outflow Limit',
    summary:
      'This rolling limit accounts for net spending and reserved funds. It can pause new Spot BUY orders. Check working orders to see which sides are active.',
    technicalNote: 'Managed YAML sets the USDT amount. An admin can switch the BUY limit on or off while the bot is stopped.',
  },
  global_drawdown: {
    title: 'Global Drawdown',
    summary:
      'Cumulative loss from the peak equity across all tracked controllers. Breaching this limit halts quoting to protect account capital.',
  },
  spot_drawdown: {
    title: 'Spot Controller Drawdown',
    summary:
      'Loss from peak PnL for the Spot market-making controller. Reaching the cap pauses Spot quoting until risk is reviewed.',
  },
  perp_drawdown: {
    title: 'Perpetual Controller Drawdown',
    summary:
      'Loss from peak PnL for the Perpetual controller. Check the drawdown status for any active restriction, including during a Spot-only session.',
  },
  quote_guard: {
    title: 'Quote Guard',
    summary:
      'Checks whether the bot’s own quotes stay within the configured price-deviation limit from the market reference price before allowing orders.',
  },
  guard_recovering: {
    title: 'Guard Recovering',
    summary:
      'Quote Guard is re-verifying live market data and order state before returning to normal admission. It clears automatically once observations stabilize.',
    technicalNote: 'Raw code: guard_recovering',
  },
  conservative_own_quantity_bound: {
    title: 'Conservative Own Quantity Bound',
    summary:
      'The bot uses a conservative estimate of its own order size when checking market depth so it does not over-estimate available liquidity.',
    technicalNote: 'Raw code: conservative_own_quantity_bound',
  },
  not_admitted_blocker: {
    title: 'Not Admitted Blocker',
    summary:
      'A protective check is currently preventing one or both quote sides from being admitted to the exchange.',
  },
  eligible_coverage: {
    title: '30m Eligible Coverage',
    summary:
      'Percentage of eligible minutes in the last 30 minutes where the bot maintained valid two-sided quotes meeting spread and depth rules.',
  },
  eligible: {
    title: 'Eligible Minute',
    summary:
      'A minute when the bot was allowed to quote on both sides and is counted toward the liquidity SLA target.',
  },
  not_eligible: {
    title: 'Not Eligible (Restricted)',
    summary:
      'A minute when a risk policy or external restriction intentionally blocked quoting on at least one side.',
  },
  unverified: {
    title: 'Unverified Minute',
    summary:
      'A minute where market or bot observation data was incomplete or stale, so compliance could not be confirmed.',
  },
  own_spread: {
    title: 'Own Spread',
    summary:
      'Distance in basis points (1 bps = 0.01%) between the bot’s best BUY or SELL order and the reference mid price.',
  },
  depth_ladder: {
    title: 'Depth Ladder',
    summary:
      'Value of working orders in each distance band around the reference mid price.',
  },
  recorded_fills_only: {
    title: 'Recorded Fills Only',
    summary:
      'Order progress is computed strictly from fills recorded in the bot’s local database and may lag the exchange if an order updated outside local tracking. Run Exchange Reconciliation to verify against the venue.',
  },
  verified_checkpoint: {
    title: 'Verified Checkpoint',
    summary:
      'A confirmed exchange-synced state proving open orders and balances match the venue, required before clearing a recovery lock.',
  },
  authenticated_connector_unavailable: {
    title: 'Authenticated Connector Unavailable',
    summary:
      'The bot runtime did not have an active authenticated exchange connection when that reconciliation check ran (for example, while stopped after a restart or if credentials were not initialized).',
    technicalNote: 'Raw code: authenticated_connector_unavailable',
  },
  long_cap: {
    title: 'Long Cap',
    summary:
      'Maximum allowed Perpetual LONG position size configured for the controller. Shows "—" when Perpetual trading is not active in the current session.',
  },
  short_cap: {
    title: 'Short Cap',
    summary:
      'Maximum allowed Perpetual SHORT position size configured for the controller. Shows "—" when Perpetual trading is not active in the current session.',
  },
  liquidation_buffer: {
    title: 'Liquidation distance',
    summary:
      'Percentage distance from the observed mark price to the exchange-reported liquidation price, accounting for position side. Zero or negative indicates the reported threshold is reached or exceeded. Entry-based distance is a historical reference when current data is unavailable.',
  },
  managed_yaml: {
    title: 'Managed YAML',
    summary:
      'Engineering manages risk limits in YAML. Verify the deployed revision and confirm that existing policy bindings are compatible before switching sessions.',
  },
  close_type_early_stop: {
    title: 'Early Stop',
    summary:
      'Normal market-making behavior: the bot intentionally closed or refreshed an executor before expiry because price moved, profile stepped, or a risk limit paused quoting.',
  },
  close_type_position_hold: {
    title: 'Position Hold',
    summary:
      'An executor ended while retaining inventory rather than immediately closing it back to quote currency.',
  },
  close_type_failed: {
    title: 'Failed Executor',
    summary:
      'This total counts failed executors across sessions for this controller. Startup errors, exhausted retries and forced shutdowns without retained fills can all count, even during a normal session switch. The total does not measure exchange rejections. Check working orders and two-sided coverage to assess current quoting.',
  },
} as const satisfies Record<string, GlossaryEntry>

export type GlossaryKey = keyof typeof GLOSSARY

export interface HumanizedReason {
  label: string
  summary: string
  rawCode: string
}

const REASON_MAP: Record<string, Omit<HumanizedReason, 'rawCode'>> = {
  authenticated_connector_unavailable: {
    label: 'Exchange connector was not ready',
    summary:
      'The bot did not have an active authenticated exchange session when this check ran (common after a cold start or while trading is stopped). If Exchange Connections shows Connected, click Request Reconciliation to run a fresh check.',
  },
  owner_unavailable: {
    label: 'Runtime owner unavailable',
    summary: 'The service could not verify an active runtime owner when the check was requested. Check service health before retrying.',
  },
  guard_recovering: {
    label: 'Quote Guard recovering',
    summary: 'Quote Guard is re-verifying market observations before resuming normal admission.',
  },
  conservative_own_quantity_bound: {
    label: 'Conservative order-size bound active',
    summary: 'Quote Guard is applying a conservative bound on the bot’s own order quantity while evaluating market depth.',
  },
  spot_outflow_buy_blocked: {
    label: 'Spot BUY paused by outflow cap',
    summary: 'The remaining allowance cannot cover the proposed BUY. Check reserved funds and recent fills.',
  },
  drawdown_global_limit: {
    label: 'Global drawdown limit breached',
    summary: 'Cumulative loss across controllers reached the configured Global Drawdown cap.',
  },
  drawdown_controller_limit: {
    label: 'Controller drawdown limit breached',
    summary: 'Loss on a specific controller reached its configured drawdown limit.',
  },
}

export function humanizeReasonCode(code: string): HumanizedReason {
  const normalized = code.trim().toLowerCase()
  const known = REASON_MAP[normalized]
  if (known) {
    return { ...known, rawCode: code }
  }
  const readable = code
    .replaceAll('_', ' ')
    .replace(/\b\w/g, (char) => char.toUpperCase())
  return {
    label: readable,
    summary: `Reported technical reason: ${code}.`,
    rawCode: code,
  }
}
