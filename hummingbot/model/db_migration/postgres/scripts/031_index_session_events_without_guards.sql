-- Match the default timeline's guard exclusion before keyset pagination.
CREATE INDEX IF NOT EXISTS idx_mm_events_session_without_guards
    ON public.mm_events (bot_id, session_id, id)
    WHERE event_type <> 'guard_changed';
