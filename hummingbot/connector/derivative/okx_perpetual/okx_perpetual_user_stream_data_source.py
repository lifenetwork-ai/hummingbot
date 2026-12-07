import asyncio
from typing import List, Optional

from hummingbot.connector.derivative.okx_perpetual import (
    okx_perpetual_constants as CONSTANTS,
    okx_perpetual_web_utils as web_utils,
)
from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_auth import OkxPerpetualAuth
from hummingbot.connector.exchange.okx.okx_web_utils import iter_websocket_events
from hummingbot.core.data_type.user_stream_tracker_data_source import UserStreamTrackerDataSource
from hummingbot.core.web_assistant.connections.data_types import WSJSONRequest, WSResponse
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory
from hummingbot.core.web_assistant.ws_assistant import WSAssistant
from hummingbot.logger import HummingbotLogger


class OkxPerpetualUserStreamDataSource(UserStreamTrackerDataSource):
    _logger: Optional[HummingbotLogger] = None
    _PRIVATE_SUBSCRIPTION_TIMEOUT = 5
    _PRIVATE_CHANNELS = {
        CONSTANTS.WS_POSITIONS_CHANNEL: "SWAP",
        CONSTANTS.WS_ORDERS_CHANNEL: "SWAP",
        CONSTANTS.WS_ACCOUNT_CHANNEL: None,
    }

    def __init__(
        self,
        auth: OkxPerpetualAuth,
        api_factory: WebAssistantsFactory,
        domain: str = CONSTANTS.DEFAULT_DOMAIN,
    ):
        super().__init__()
        self._domain = domain
        self._api_factory = api_factory
        self._auth = auth
        self._ws_assistants: List[WSAssistant] = []

    @property
    def last_recv_time(self) -> float:
        """
        Returns the time of the last received message

        :return: the timestamp of the last received message in seconds
        """
        t = 0.0
        if len(self._ws_assistants) > 0:
            t = min([wsa.last_recv_time for wsa in self._ws_assistants])
        return t

    async def listen_for_user_stream(self, output: asyncio.Queue):
        """
        Connects to the user private channel in the exchange using a websocket connection. With the established
        connection listens to all balance events and order updates provided by the exchange, and stores them in the
        output queue

        :param output: the queue to use to store the received messages
        """
        tasks_future = None
        try:
            tasks = []
            tasks.append(
                self._listen_for_user_stream_on_url(
                    url=web_utils.wss_linear_private_url(self._domain), output=output
                )
            )
            tasks_future = asyncio.gather(*tasks)
            await tasks_future

        except asyncio.CancelledError:
            tasks_future and tasks_future.cancel()
            raise

    async def _listen_for_user_stream_on_url(self, url: str, output: asyncio.Queue):
        while True:
            # A failed connection attempt must not clean up the previous
            # iteration's already-disconnected/removed assistant.
            ws: Optional[WSAssistant] = None
            try:
                ws = await self._get_connected_websocket_assistant(url)
                await self._subscribe_to_channels(ws, url)
                await self._process_websocket_messages(websocket_assistant=ws, queue=output)
                continue
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger().exception(
                    f"Unexpected error while listening to user stream {url}. Retrying after 5 seconds..."
                )
            finally:
                if ws in self._ws_assistants:
                    self._ws_assistants.remove(ws)
                await self._on_user_stream_interruption(ws)
            await self._sleep(5.0)

    async def _get_connected_websocket_assistant(self, ws_url: str) -> WSAssistant:
        ws: WSAssistant = await self._api_factory.get_ws_assistant()
        try:
            await ws.connect(ws_url=ws_url, message_timeout=CONSTANTS.SECONDS_TO_WAIT_TO_RECEIVE_MESSAGE)
            await self._authenticate(ws)
        except (Exception, asyncio.CancelledError):
            # The stream listener only owns the assistant after this method returns.
            await self._on_user_stream_interruption(ws)
            raise
        return ws

    async def _authenticate(self, ws: WSAssistant):
        """
        Authenticates user to websocket
        """
        auth_args: List[str] = self._auth.get_ws_auth_args()
        payload = {"op": "login", "args": auth_args}
        login_request: WSJSONRequest = WSJSONRequest(payload=payload)
        await ws.send(login_request)
        response: WSResponse = await ws.receive()
        message = response.data

        if message["event"] != "login":
            self.logger().error("Error authenticating the private websocket connection")
            raise IOError("Private websocket connection authentication failed")

    async def _subscribe_to_channels(self, ws: WSAssistant, url: str):
        try:
            for channel, instrument in self._PRIVATE_CHANNELS.items():
                arg = {"channel": channel}
                if instrument is not None:
                    arg["instType"] = instrument
                await ws.send(WSJSONRequest({"op": "subscribe", "args": [arg]}))
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger().exception(
                f"Unexpected error occurred subscribing to private account and orders channels {url}..."
            )
            raise

    async def _process_websocket_messages(self, websocket_assistant: WSAssistant, queue: asyncio.Queue):
        pending = set(self._PRIVATE_CHANNELS.items())
        async with asyncio.timeout(self._PRIVATE_SUBSCRIPTION_TIMEOUT) as deadline:
            async for event in iter_websocket_events(websocket_assistant):
                event_type = event.get("event")
                if event_type == "notice" and str(event.get("code")) == "64008":
                    self.logger().info("OKX announced a private WebSocket upgrade. Reconnecting.")
                    return
                if event_type in {"error", "channel-conn-count-error"}:
                    raise ConnectionError(f"OKX private subscription rejected ({event_type}).")
                if pending and event_type == "subscribe":
                    arg = event.get("arg")
                    if isinstance(arg, dict):
                        pending.discard((arg.get("channel"), arg.get("instType")))
                    if not pending:
                        deadline.reschedule(None)
                        self._ws_assistants.append(websocket_assistant)
                        self.logger().info("Subscribed to private account, positions and orders channels.")
                await self._process_event_message(event, queue)
        if pending:
            raise ConnectionError("OKX private socket ended before subscriptions were confirmed.")

    async def _subscribe_channels(self, websocket_assistant: WSAssistant):
        pass  # unused

    async def _connected_websocket_assistant(self) -> WSAssistant:
        pass  # unused
