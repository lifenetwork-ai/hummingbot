"""Console-only service logging using Cloud Logging's structured fields."""
import json
import logging
import os
import sys
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit

from hummingbot.client.config.defaults import DEFAULT_ENV_CONFIG
from hummingbot.client.config.runtime_config import RuntimeConfigurationError
from hummingbot.logger import HummingbotLogger


class ServiceFormatter(logging.Formatter):
    def __init__(self, style, values, host=None):
        super().__init__()
        self.style = style
        self.host = host
        # Redact known configured credentials, including decoded DSN passwords.
        # This cannot identify arbitrary secrets invented inside upstream messages.
        secrets = {value for key, value in values.items() if value and any(
            token in key.upper() for token in ("PASSWORD", "PASSPHRASE", "SECRET", "API_KEY", "DATABASE_URL"))}
        try:
            password = urlsplit(values.get("DATABASE_URL", "")).password
            if password:
                secrets.update((password, unquote(password)))
        except ValueError:
            pass
        self.secrets = sorted((value for value in secrets if len(value) >= 4), key=len, reverse=True)

    def redact(self, value):
        from hummingbot.core.credential_redaction import sensitive_values
        secrets = sorted(set(self.secrets).union(secret for secret in sensitive_values() if len(secret) >= 4), key=len, reverse=True)
        for secret in secrets:
            value = value.replace(secret, "[REDACTED]")
        return value

    def format(self, record):
        # EVENT/METRIC numeric levels are admitted only with DEBUG. NETWORK is
        # promoted at its call site, before logger-level filtering can drop it.
        severity = ("CRITICAL" if record.levelno >= logging.CRITICAL else
                    "ERROR" if record.levelno >= logging.ERROR else
                    "WARNING" if record.levelno >= logging.WARNING else
                    "INFO" if record.levelno >= logging.INFO else "DEBUG")
        host = self.host
        owner = getattr(host, "owner", None)
        payload = dict(
            timestamp=datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            severity=severity, message=record.getMessage(), logger=record.name,
            bot_id=getattr(getattr(host, "settings", None), "bot_id", os.environ.get("BOT_ID", DEFAULT_ENV_CONFIG["BOT_ID"])),
            config=getattr(owner, "config_file_path", None) or "-",
            owner_uuid=getattr(owner, "owner_uuid", None) or "-",
            owner_generation=getattr(owner, "generation", None) or 0,
            revision=getattr(host, "revision", None) or os.environ.get("K_REVISION") or os.environ.get("COMMIT_SHA") or "local")
        for name in ("event", "price_limit_source", "wallet_retry_state", "wallet_cover_denial", "reason_code",
                     "market_mid", "reference_price", "deviation_bps", "max_deviation_bps", "resume_deviation_bps", "duration_ms",
                     "proof_reason_code", "scope", "session_id", "command_id", "error_type", "request_id", "actor_id",
                     "engine_phase", "engine_reason_code", "connection_reused", "headers_sent",
                     "asset", "currency_ms", "account_ms", "wallet_frame_ms", "wallet_row_ms", "wallet_changed_fields", "wallet_cash_split",
                     "wallet_signed_cash_split", "wallet_cash_gap_match", "wallet_refresh_action", "wallet_cash_change",
                     "wallet_available_change", "wallet_mark_recheck_reason", "wallet_mark_gap_band", "wallet_mark_upl_changed", "wallet_mark_blocker",
                     "wallet_read_in_flight", "wallet_overlap_retention",
                     "wallet_overlap_fill_checks", "wallet_resolved_fill_checks",
                     "wallet_reads_total", "wallet_fault_reads_total", "wallet_shared_sweeps_total", "wallet_inflight_matches_total", "wallet_fault_ms_total",
                     "wallet_book_cause", "wallet_fill_denials", "wallet_keep_ids", "wallet_keep_deadline_ns", "wallet_fill_applied",
                     "wallet_fill_reads_total", "wallet_fill_books_total", "wallet_fill_handoffs_total", "wallet_fill_read_result",
                     "wallet_fill_reviews_total", "wallet_fill_peers_total",
                     "wallet_shadow_total", "wallet_shadow_differences_total", "wallet_shadow_unsupported_total", "wallet_shadow_dropped_total",
                     "wallet_shadow_last", "wallet_shadow_quote_ms", "wallet_shadow_base_ms",
                     "wallet_cash_preserving_marks_total", "wallet_fixed_hold_marks_total", "wallet_order_backed_marks_total",
                     "wallet_fill_keeps_total", "wallet_fill_buy_peers_total", "wallet_fill_sell_peers_total",
                     "wallet_principal_buy_dispatch_total", "wallet_principal_sell_dispatch_total",
                     "wallet_cash_capped_marks_total", "wallet_signed_surplus_marks_total",
                     "wallet_urgent_polls_total", "wallet_open_peers_skipped_total", "wallet_capped_equity_matches_total",
                     "wallet_mark_echo_matches_total", "wallet_slow_retries_total", "wallet_slow_retry_confirmed_total",
                     "wallet_prefetch_retries_total", "wallet_prefetch_retry_confirmed_total",
                     "wallet_refresh_deferrals_total", "wallet_read_p90_ms", "wallet_prefetch_after_ms", "wallet_cash_capped",
                     "wallet_episode_ms", "wallet_episode_reads", "wallet_reader_wait_ms", "wallet_rest_ms", "wallet_followup_wait_ms",
                     "wallet_wait_ms", "wallet_read_age_ms", "wallet_last_frame_age_ms", "wallet_retry_matches_total", "wallet_handoff_levels",
                     "wallet_retained_buy_peers", "wallet_retained_sell_peers", "proof_cancel_prefetch",
                     "proof_status_us", "proof_fills_us", "proof_recheck_us", "proof_record_us", "proof_apply_us",
                     "proof_release_us", "proof_total_us",
                     "retention_denial", "retention_detail", "retention_executor", "wallet_fault_cause",
                     "withdrawal_trigger", "withdrawal_decisions", "wallet_evidence_version", "wallet_frame_version",
                     "two_sided_ms", "restricted_two_sided_ms", "buy_missing_ms", "sell_missing_ms", "eligibility_unknown_ms",
                     "buy_add_blocked_ms", "sell_add_blocked_ms", "retained_buy_level_ms", "retained_sell_level_ms",
                     "withdrawal_reasons", "withdrawal_stages", "withdrawal_policy", "market_detail",
                     "buy_wait_stage", "sell_wait_stage", "ownership_reason_code", "sqlstate", "connection_invalidated",
                     "ownership_backend_pid", "child_pid", "probe_started_at_ns", "probe_finished_at_ns",
                     "recovery_probe_started_at_ns", "recovery_probe_finished_at_ns",
                     "order_count", "retry_count", "recovery_stage", "ledger_table", "ledger_range", "rows_hashed", "rows_reused", "fetch_size", "elapsed_ms",
                     "ownership_check_started_at_ns", "ownership_check_finished_at_ns",
                     "history_ready_at_start", "history_wait_ms",
                     "ownership_writer_overlap", "ownership_writer_observed_us", "ownership_writer_in_flight"):
            value = getattr(record, name, None)
            if isinstance(value, (str, int, bool)):
                payload[name] = value
        session_id = getattr(getattr(host, "mm_session", None), "id", None)
        if isinstance(session_id, str) and "session_id" not in payload:
            payload["session_id"] = session_id
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)
        if self.style == "json":
            # Redact before JSON escaping, including secrets containing newlines.
            payload = {key: self.redact(value) if isinstance(value, str) else value for key, value in payload.items()}
            return json.dumps(payload, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        text = (f"{payload['timestamp']} {severity} {record.name} bot={payload['bot_id']} "
                f"config={payload['config']} owner={payload['owner_uuid']} generation={payload['owner_generation']} "
                f"revision={payload['revision']} {payload['message']}")
        for name in ('request_id', 'actor_id'):
            if name in payload:
                text += f" {name}={payload[name]}"
        if "exception" in payload:
            text += "\n" + payload["exception"]
        if "stack" in payload:
            text += "\n" + payload["stack"]
        return self.redact(text)


def configure_service_logging(host=None, *, environ=None, reset=False, level_override=None):
    values = os.environ if environ is None else environ
    level = (level_override or values.get("LOG_LEVEL", DEFAULT_ENV_CONFIG["LOG_LEVEL"])).strip().upper()
    style = values.get("LOG_FORMAT", DEFAULT_ENV_CONFIG["LOG_FORMAT"]).strip().lower()
    if level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        raise RuntimeConfigurationError("LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR or CRITICAL.")
    if style not in ("json", "text"):
        raise RuntimeConfigurationError("LOG_FORMAT must be json or text.")
    root = logging.getLogger()
    if reset or not root.handlers:
        logging.basicConfig(stream=sys.stdout, force=True)
    root.setLevel(level)
    logging.raiseExceptions = False
    # SQLAlchemy uses effective logger levels to decide whether to render SQL
    # and bound values even when engine.echo=False. Keep those out of DEBUG too.
    logging.getLogger("sqlalchemy").setLevel(logging.WARNING)
    logging.captureWarnings(True)
    HummingbotLogger.network_log_level = logging.WARNING
    formatter = ServiceFormatter(style, values, host)
    for handler in root.handlers:
        # Propagating child loggers bypass the root logger's threshold.
        handler.setLevel(level)
        handler.setFormatter(formatter)
