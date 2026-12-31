"""Stable readiness reason codes shared by the MM controller and service."""

PENDING_QUOTE_REASONS = frozenset({
    'active_executor', 'cooldown', 'wallet_requote_wait', 'cancel_capacity_wait', 'proposal_pending_confirmation',
})

MARKET_DATA_WAITS = frozenset({
    "reference_pair_unavailable", "stale_reference", "invalid_book", "reference_out_of_bounds", "quote_out_of_bounds",
    "market_price_unavailable", "market_data_unavailable", "reference_deviation", "sideways_breakout", "guard_recovering",
    "bootstrap_band", "bootstrap_range", "bootstrap_quote_crossing", "market_liquidity_unqualified", "bootstrap_anchor_mismatch",
    "candles_unavailable", "volatility_paused",
})
MM_READINESS_REASONS = MARKET_DATA_WAITS | {
    "perpetual_account_not_confirmed", "account_balance_unavailable", "fee_basis_unavailable", "bootstrap_binding_unavailable",
    "bootstrap_not_started", "bootstrap_checkpoint_pending", "bootstrap_expired", "volatility_checkpoint_pending",
}
