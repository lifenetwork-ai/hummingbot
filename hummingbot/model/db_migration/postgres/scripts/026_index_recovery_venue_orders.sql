-- Performance-only index for the per-page recovery proof.
-- Order/fill identity is still checked against the native connector, trades and journal.
CREATE INDEX IF NOT EXISTS idx_orders_exchange_order_id
    ON public.orders (exchange_order_id) WHERE exchange_order_id IS NOT NULL;
