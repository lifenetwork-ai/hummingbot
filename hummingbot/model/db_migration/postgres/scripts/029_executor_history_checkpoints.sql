-- No backfill or rewrite of executors. The first consistent read builds its own baseline.
CREATE TABLE IF NOT EXISTS executor_history_checkpoints (
    controller_id TEXT PRIMARY KEY,
    payload JSONB NOT NULL
);

-- Only outstanding changes. Never use a sequence high-water mark: an earlier
-- transaction may commit after a later one has already been checkpointed.
CREATE TABLE IF NOT EXISTS executor_history_changes (
    controller_id TEXT NOT NULL,
    change_id BIGINT GENERATED ALWAYS AS IDENTITY,
    close_type INTEGER,
    net_pnl_quote DOUBLE PRECISION,
    filled_amount_quote DOUBLE PRECISION,
    PRIMARY KEY (controller_id, change_id)
);
CREATE INDEX IF NOT EXISTS idx_executor_history_rebuild
    ON executor_history_changes (controller_id) WHERE net_pnl_quote IS NULL;

CREATE OR REPLACE FUNCTION capture_executor_history() RETURNS trigger
LANGUAGE plpgsql AS $history$
BEGIN
    IF TG_OP = 'TRUNCATE' THEN
        DELETE FROM public.executor_history_checkpoints;
        DELETE FROM public.executor_history_changes;
    ELSIF TG_OP = 'INSERT' THEN
        IF NEW.controller_id IS NOT NULL THEN
            INSERT INTO public.executor_history_changes
                (controller_id, close_type, net_pnl_quote, filled_amount_quote)
            VALUES (NEW.controller_id, NEW.close_type, NEW.net_pnl_quote, NEW.filled_amount_quote);
        END IF;
    ELSE
        IF TG_OP = 'UPDATE' THEN
            IF (OLD.controller_id, OLD.close_type, OLD.net_pnl_quote, OLD.filled_amount_quote)
               IS NOT DISTINCT FROM
               (NEW.controller_id, NEW.close_type, NEW.net_pnl_quote, NEW.filled_amount_quote) THEN
                RETURN NULL;
            END IF;
            IF NEW.controller_id IS NOT NULL AND NEW.controller_id IS DISTINCT FROM OLD.controller_id THEN
                INSERT INTO public.executor_history_changes (controller_id) VALUES (NEW.controller_id);
            END IF;
        END IF;
        -- NULL PnL marks a rebuild. Subtracting a prior rounded contribution
        -- cannot reproduce the original Float -> Decimal addition order.
        IF OLD.controller_id IS NOT NULL THEN
            INSERT INTO public.executor_history_changes (controller_id) VALUES (OLD.controller_id);
        END IF;
    END IF;
    RETURN NULL;
END
$history$;

DROP TRIGGER IF EXISTS capture_executor_history ON executors;
CREATE TRIGGER capture_executor_history AFTER INSERT OR UPDATE OR DELETE ON executors
    FOR EACH ROW EXECUTE FUNCTION capture_executor_history();
DROP TRIGGER IF EXISTS clear_executor_history ON executors;
CREATE TRIGGER clear_executor_history AFTER TRUNCATE ON executors
    FOR EACH STATEMENT EXECUTE FUNCTION capture_executor_history();

-- Adopting an untracked schema may reinstall previously absent triggers.
-- Only baselines made with continuous change capture are trustworthy.
DELETE FROM executor_history_checkpoints;
DELETE FROM executor_history_changes;
