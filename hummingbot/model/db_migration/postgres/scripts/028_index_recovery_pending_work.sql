-- Recovery checks all unapplied work, including unexpected journal kinds.
CREATE INDEX IF NOT EXISTS idx_runtime_journal_unapplied_id
    ON public.runtime_journal (id) WHERE applied IS FALSE;

-- Keep the JSON path identical to the executor ownership check in recovery_pending_fills.
CREATE INDEX IF NOT EXISTS idx_submission_attempts_executor_id
    ON public.submission_attempts ((context #>> '{executor,id}'));
