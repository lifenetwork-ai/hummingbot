"""Lightweight scope for the reviewed OKX order and wallet paths."""

OKX_CONNECTORS = ("okx", "okx_perpetual")


def service_recorder_for(connector):
    # Generic order events also run in standalone connector processes. Avoid
    # loading SQL and strategy modules on their event loop for unrelated venues.
    if getattr(connector, "name", None) not in OKX_CONNECTORS:
        return None
    from hummingbot.connector.markets_recorder import MarketsRecorder

    return MarketsRecorder.service_recorder_for(connector)
