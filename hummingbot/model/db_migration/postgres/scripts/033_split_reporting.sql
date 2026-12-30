-- No rewrite of bot_state or the order ledger. One current observation per bot.
CREATE TABLE IF NOT EXISTS public.bot_owner_pulses (
    bot_id text PRIMARY KEY, owner_uuid text NOT NULL, owner_generation bigint NOT NULL,
    control_version bigint NOT NULL, revision text, observed_at timestamptz NOT NULL,
    details jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS public.bot_display_snapshots (
    bot_id text PRIMARY KEY, owner_uuid text NOT NULL, owner_generation bigint NOT NULL,
    control_version bigint NOT NULL, revision text, session_id text, session_generation bigint,
    sequence bigint NOT NULL, captured_at timestamptz NOT NULL, payload_version integer NOT NULL,
    display jsonb NOT NULL, checkpoint jsonb
);
CREATE TABLE IF NOT EXISTS public.reporting_outbox (
    event_key text PRIMARY KEY, bot_id text NOT NULL, source_at timestamptz NOT NULL,
    payload jsonb NOT NULL, attempts integer NOT NULL DEFAULT 0,
    due_at timestamptz DEFAULT clock_timestamp(), error_code text, completed_at timestamptz
);
CREATE INDEX IF NOT EXISTS idx_reporting_outbox_due
    ON public.reporting_outbox (bot_id, due_at, event_key) WHERE completed_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_reporting_outbox_cleanup
    ON public.reporting_outbox (bot_id, completed_at) WHERE completed_at IS NOT NULL;
