import sys

from hummingbot.connector import okx_order_terms
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.in_flight_order import OrderState

ORDER_TYPE_MAP = okx_order_terms.ORDER_TYPE_MAP

CLIENT_ID_PREFIX = "93027a12dac34fBC"
MAX_ID_LEN = 32
SECONDS_TO_WAIT_TO_RECEIVE_MESSAGE = 30 * 0.8

# URL mapping based on where account is registered:
# sourced from https://app.okx.com/docs-v5/en/#overview-account-mode and https://my.okx.com/docs-v5/en/#overview-account-mode

subdomain_to_api_subdomain = {
    "www": "www",
    "app": "us",
    "my": "eea"
}


def get_okx_base_url(sub_domain: str) -> str:
    """Returns OKX REST base URL based on API subdomain ("www", "us", "eea")"""
    return f"https://{subdomain_to_api_subdomain[sub_domain]}.okx.com/"


def get_ws_url(sub_domain: str) -> str:
    """Returns OKX WebSocket base URL based on API subdomain ("www", "us", "eea")"""
    if sub_domain == "www":
        return "wss://ws.okx.com"
    else:
        return f"wss://ws{subdomain_to_api_subdomain[sub_domain]}.okx.com"


DEFAULT_DOMAIN = get_okx_base_url("www")


def get_okx_ws_uri_public(sub_domain):
    return f"{get_ws_url(sub_domain)}/ws/v5/public"


def get_okx_ws_uri_private(sub_domain):
    return f"{get_ws_url(sub_domain)}/ws/v5/private"


# REST API endpoints
OKX_SERVER_TIME_PATH = '/api/v5/public/time'
OKX_INSTRUMENTS_PATH = '/api/v5/public/instruments'
OKX_TICKER_PATH = '/api/v5/market/ticker'
OKX_TICKERS_PATH = '/api/v5/market/tickers'
OKX_ORDER_BOOK_PATH = '/api/v5/market/books'

# Auth required
OKX_PLACE_ORDER_PATH = "/api/v5/trade/order"
OKX_ORDER_DETAILS_PATH = '/api/v5/trade/order'
OKX_ORDER_DETAILS_LIMIT_ID = f'GET {OKX_ORDER_DETAILS_PATH}'
OKX_OPEN_ORDERS_PATH = '/api/v5/trade/orders-pending'
OKX_ORDER_HISTORY_PATH = '/api/v5/trade/orders-history'
OKX_ORDER_HISTORY_ARCHIVE_PATH = '/api/v5/trade/orders-history-archive'
OKX_ORDER_CANCEL_PATH = '/api/v5/trade/cancel-order'
OKX_BATCH_ORDER_CANCEL_PATH = '/api/v5/trade/cancel-batch-orders'
OKX_BALANCE_PATH = '/api/v5/account/balance'
OKX_ACCOUNT_CONFIG_PATH = '/api/v5/account/config'
OKX_TRADE_FILLS_PATH = "/api/v5/trade/fills"
OKX_TRADE_FILLS_HISTORY_PATH = "/api/v5/trade/fills-history"

# WebSocket channels
OKX_WS_ACCOUNT_CHANNEL = "account"
OKX_WS_ORDERS_CHANNEL = "orders"
OKX_WS_PUBLIC_TRADES_CHANNEL = "trades"
OKX_WS_PUBLIC_BOOKS_CHANNEL = "books"

OKX_WS_CHANNELS = {
    OKX_WS_ACCOUNT_CHANNEL,
    OKX_WS_ORDERS_CHANNEL
}

# Rate limiting
WS_CONNECTION_LIMIT_ID = "WSConnection"
WS_REQUEST_LIMIT_ID = "WSRequest"
WS_SUBSCRIPTION_LIMIT_ID = "WSSubscription"
WS_LOGIN_LIMIT_ID = "WSLogin"
WS_SUBSCRIPTION_RATE_LIMIT = RateLimit(WS_SUBSCRIPTION_LIMIT_ID, limit=240, time_interval=60 * 60)

ORDER_STATE = {
    "live": OrderState.OPEN,
    "filled": OrderState.FILLED,
    "partially_filled": OrderState.PARTIALLY_FILLED,
    "canceled": OrderState.CANCELED,
}

NO_LIMIT = sys.maxsize

RATE_LIMITS = [
    RateLimit(WS_CONNECTION_LIMIT_ID, limit=3, time_interval=1),
    RateLimit(WS_REQUEST_LIMIT_ID, limit=100, time_interval=10),
    RateLimit(WS_LOGIN_LIMIT_ID, limit=1, time_interval=15),
    RateLimit(limit_id=OKX_SERVER_TIME_PATH, limit=10, time_interval=2),
    RateLimit(limit_id=OKX_INSTRUMENTS_PATH, limit=20, time_interval=2),
    RateLimit(limit_id=OKX_TICKER_PATH, limit=20, time_interval=2),
    RateLimit(limit_id=OKX_TICKERS_PATH, limit=20, time_interval=2),
    RateLimit(limit_id=OKX_ORDER_BOOK_PATH, limit=20, time_interval=2),
    RateLimit(limit_id=OKX_PLACE_ORDER_PATH, limit=20, time_interval=2),
    # OKX budgets order-details GET separately from place-order POST and allows
    # 60 reads/2s per instrument. Leave room for concurrent venue activity.
    RateLimit(limit_id=OKX_ORDER_DETAILS_LIMIT_ID, limit=50, time_interval=2),
    RateLimit(limit_id=OKX_OPEN_ORDERS_PATH, limit=20, time_interval=2),
    RateLimit(limit_id=OKX_ORDER_HISTORY_PATH, limit=40, time_interval=2),
    RateLimit(limit_id=OKX_ORDER_HISTORY_ARCHIVE_PATH, limit=20, time_interval=2),
    # OKX allows 60 single cancels per 2s per instrument, independent of
    # placement. Allow two 20-order withdrawals, leaving venue headroom.
    # https://www.okx.com/docs-v5/en/#order-book-trading-trade-post-cancel-order
    RateLimit(limit_id=OKX_ORDER_CANCEL_PATH, limit=40, time_interval=2),
    RateLimit(limit_id=OKX_BATCH_ORDER_CANCEL_PATH, limit=300, time_interval=2),
    RateLimit(limit_id=OKX_BALANCE_PATH, limit=10, time_interval=2),
    RateLimit(limit_id=OKX_ACCOUNT_CONFIG_PATH, limit=5, time_interval=2),
    RateLimit(limit_id=OKX_TRADE_FILLS_HISTORY_PATH, limit=10, time_interval=2),
    RateLimit(limit_id=OKX_TRADE_FILLS_PATH, limit=60, time_interval=2),
]
