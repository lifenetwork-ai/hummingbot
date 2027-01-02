-- Reconciliation selects recently updated orders per market before loading evidence.
-- Older open orders use the partial index from migration 027.
CREATE INDEX IF NOT EXISTS idx_orders_market_last_update_id
    ON orders (market, last_update_timestamp DESC, id);
