-- Match the terminal-status predicate used by AdminStore.orders.
CREATE INDEX IF NOT EXISTS idx_orders_open_creation_timestamp_id
    ON orders (creation_timestamp, id)
    WHERE last_status NOT IN ('BuyOrderCompleted', 'SellOrderCompleted', 'OrderCancelled', 'OrderFailure', 'OrderExpired');
