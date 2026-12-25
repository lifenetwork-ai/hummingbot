-- Sparse, disposable proofs. Never backfill or rewrite a financial table at deploy.
CREATE TABLE IF NOT EXISTS public.recovery_ledger_ranges (
    ledger text NOT NULL,
    range_no bigint NOT NULL,
    row_count bigint,
    digest bytea,
    seal bytea,
    PRIMARY KEY (ledger, range_no)
);

-- A move invalidates BOTH physical ranges. No new row or sequence on the
-- normal write path. Publication holds SHARE on the source relation. The
-- volatile DELETE sees a fresh snapshot after that lock at READ COMMITTED.
-- A writer with a pinned older snapshot instead uses the unique constraint:
-- a conflicting, invisible publication must abort with serialization failure.
CREATE OR REPLACE FUNCTION public.invalidate_recovery_range() RETURNS trigger
LANGUAGE plpgsql VOLATILE AS $ranges$
DECLARE
    old_range bigint;
    new_range bigint;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        old_range := (OLD.ctid::text::point)[0]::bigint / 1024;
    END IF;
    IF TG_OP <> 'DELETE' THEN
        new_range := (NEW.ctid::text::point)[0]::bigint / 1024;
    END IF;
    IF current_setting('transaction_isolation') IN ('repeatable read', 'serializable') THEN
        INSERT INTO public.recovery_ledger_ranges (ledger, range_no)
        SELECT TG_TABLE_NAME, n FROM (VALUES (old_range), (new_range)) v(n)
        WHERE n IS NOT NULL GROUP BY n ORDER BY n
        ON CONFLICT (ledger, range_no) DO UPDATE SET row_count=NULL, digest=NULL, seal=NULL;
    ELSE
        DELETE FROM public.recovery_ledger_ranges
        WHERE ledger=TG_TABLE_NAME AND range_no IN (old_range, new_range);
    END IF;
    RETURN NULL;
END
$ranges$;

-- TRUNCATE, CLUSTER and table rewrites change the relfilenode in the seal.
DO $install$
DECLARE
    ledger text;
BEGIN
    FOREACH ledger IN ARRAY ARRAY['orders','order_statuses','trade_fills','runtime_journal','submission_attempts','market_states']
    LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS invalidate_recovery_range ON public.%I', ledger);
        EXECUTE format('CREATE TRIGGER invalidate_recovery_range AFTER INSERT OR UPDATE OR DELETE ON public.%I
                        FOR EACH ROW EXECUTE FUNCTION public.invalidate_recovery_range()', ledger);
        EXECUTE format('ALTER TABLE public.%I ENABLE ALWAYS TRIGGER invalidate_recovery_range', ledger);
    END LOOP;
END
$install$;
DELETE FROM public.recovery_ledger_ranges;
