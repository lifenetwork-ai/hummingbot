-- A pending contribution can be corrected before its first consumption.
-- Legacy deltas have no identity and still force a rebuild on correction.
ALTER TABLE public.executor_history_changes ADD COLUMN IF NOT EXISTS executor_id TEXT;
CREATE INDEX IF NOT EXISTS idx_executor_history_pending_id
    ON public.executor_history_changes (executor_id) WHERE executor_id IS NOT NULL;

CREATE OR REPLACE FUNCTION public.capture_executor_history() RETURNS trigger
LANGUAGE plpgsql AS $history$
BEGIN
    IF TG_OP = 'TRUNCATE' THEN
        DELETE FROM public.executor_history_checkpoints;
        DELETE FROM public.executor_history_changes;
        RETURN NULL;
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF (OLD.id, OLD.controller_id, OLD.close_type, OLD.net_pnl_quote, OLD.filled_amount_quote)
           IS NOT DISTINCT FROM
           (NEW.id, NEW.controller_id, NEW.close_type, NEW.net_pnl_quote, NEW.filled_amount_quote) THEN
            RETURN NULL;
        END IF;
    END IF;
    IF TG_OP <> 'INSERT' AND OLD.controller_id IS NOT NULL THEN
        -- Compete with the checkpoint consumer on the same row. If it won,
        -- the prior value is already in the baseline and must be rebuilt.
        DELETE FROM public.executor_history_changes
        WHERE executor_id = OLD.id AND controller_id = OLD.controller_id;
        IF NOT FOUND THEN
            INSERT INTO public.executor_history_changes (controller_id) VALUES (OLD.controller_id);
        END IF;
    END IF;
    IF TG_OP <> 'DELETE' AND NEW.controller_id IS NOT NULL THEN
        INSERT INTO public.executor_history_changes
            (controller_id, executor_id, close_type, net_pnl_quote, filled_amount_quote)
        VALUES (NEW.controller_id, NEW.id, NEW.close_type, NEW.net_pnl_quote, NEW.filled_amount_quote);
    END IF;
    RETURN NULL;
END
$history$;
