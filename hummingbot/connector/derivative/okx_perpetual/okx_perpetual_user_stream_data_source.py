import asyncio
from typing import List, NamedTuple, Optional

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


class PrivateStreamConnection(NamedTuple):
    task: asyncio.Task
    ready: asyncio.Future
    upgrade_notice: asyncio.Future


class OkxPerpetualUserStreamDataSource(UserStreamTrackerDataSource):
    _logger: Optional[HummingbotLogger] = None
    _PRIVATE_SUBSCRIPTION_TIMEOUT = 5
    _PRIVATE_CLOSE_TIMEOUT = 5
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
        closing = set()

        def schedule_close(ws):
            task = asyncio.create_task(self._close_private_socket(ws))
            closing.add(task)
            task.add_done_callback(closing.discard)

        try:
            await self._supervise_private_stream(url, output, schedule_close)
        finally:
            if closing:
                await asyncio.gather(*closing)

    async def _supervise_private_stream(self, url, output, schedule_close):
        loop = asyncio.get_running_loop()

        def start_connection(*, replaces=None):
            ready = loop.create_future()
            upgrade_notice = loop.create_future()

            def confirmed():
                ready.set_result(None)
                if replaces is not None:
                    replaces.task.cancel()

            task = asyncio.create_task(self._run_private_stream(
                url, output, confirmed, upgrade_notice, schedule_close, replacing=replaces is not None,
            ))
            return PrivateStreamConnection(task, ready, upgrade_notice)

        while True:
            active = start_connection()
            replacement = None
            retired = None
            try:
                while True:
                    await asyncio.wait((active.task, active.upgrade_notice), return_when=asyncio.FIRST_COMPLETED)
                    if active.task.done():
                        await active.task
                        break

                    replacement = start_connection(replaces=active)
                    await asyncio.wait((active.task, replacement.task, replacement.ready), return_when=asyncio.FIRST_COMPLETED)
                    if replacement.ready.done() or active.task.done():
                        retired, active, replacement = active, replacement, None
                        await asyncio.shield(asyncio.gather(retired.task, return_exceptions=True))
                        retired = None
                        continue

                    await asyncio.gather(replacement.task, return_exceptions=True)
                    replacement = None
                    self.logger().warning("OKX private WebSocket replacement failed. Retrying while the current socket is active.")
                    await asyncio.wait((active.task,), timeout=5)
                continue
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger().exception(
                    f"Unexpected error while listening to user stream {url}. Retrying after 5 seconds..."
                )
            finally:
                tasks = [connection.task for connection in (active, replacement, retired) if connection is not None]
                for task in tasks:
                    if not task.cancelling():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            await self._sleep(5.0)

    async def _run_private_stream(self, url, output, confirmed, upgrade_notice, schedule_close, *, replacing):
        ws = None
        try:
            # The candidate must release its socket even if the upgrade handshake stalls.
            handshake_timeout = CONSTANTS.SECONDS_TO_WAIT_TO_RECEIVE_MESSAGE if replacing else None
            async with asyncio.timeout(handshake_timeout):
                ws = await self._get_connected_websocket_assistant(url, schedule_close=schedule_close)
                await self._subscribe_to_channels(ws, url)
            await self._process_websocket_messages(ws, output, confirmed, upgrade_notice, replacing=replacing)
        finally:
            if ws in self._ws_assistants:
                self._ws_assistants.remove(ws)
            if ws is not None:
                schedule_close(ws)

    async def _close_private_socket(self, ws):
        try:
            async with asyncio.timeout(self._PRIVATE_CLOSE_TIMEOUT):
                await self._on_user_stream_interruption(ws)
        except Exception:
            self.logger().warning("Failed to finish closing an OKX private WebSocket.")

    async def _get_connected_websocket_assistant(self, ws_url: str, *, schedule_close=None) -> WSAssistant:
        ws: WSAssistant = await self._api_factory.get_ws_assistant()
        try:
            await ws.connect(ws_url=ws_url, message_timeout=CONSTANTS.SECONDS_TO_WAIT_TO_RECEIVE_MESSAGE)
            await self._authenticate(ws)
        except (Exception, asyncio.CancelledError):
            if schedule_close is None:
                await self._close_private_socket(ws)
            else:
                schedule_close(ws)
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

    async def _process_websocket_messages(self, websocket_assistant, queue, confirmed, upgrade_notice, *, replacing):
        pending = set(self._PRIVATE_CHANNELS.items())
        snapshots = []
        async with asyncio.timeout(self._PRIVATE_SUBSCRIPTION_TIMEOUT) as deadline:
            async for event in iter_websocket_events(websocket_assistant):
                event_type = event.get("event")
                if event_type == "notice" and str(event.get("code")) == "64008":
                    if pending:
                        raise ConnectionError("OKX private socket will close before subscriptions were confirmed.")
                    if not upgrade_notice.done():
                        self.logger().info("OKX announced a private WebSocket upgrade. Preparing a replacement.")
                        upgrade_notice.set_result(None)
                    continue
                if event_type in {"error", "channel-conn-count-error"}:
                    raise ConnectionError(f"OKX private subscription rejected ({event_type}).")
                if pending and event_type == "subscribe":
                    arg = event.get("arg")
                    if isinstance(arg, dict):
                        pending.discard((arg.get("channel"), arg.get("instType")))
                    if not pending:
                        deadline.reschedule(None)
                        self._ws_assistants.append(websocket_assistant)
                        confirmed()
                        self.logger().info("Subscribed to private account, positions and orders channels.")
                if snapshots and (not pending or not self._ws_assistants):
                    for frame in snapshots:
                        await self._process_event_message(frame, queue)
                    snapshots.clear()
                if replacing and pending and self._ws_assistants:
                    arg = event.get("arg")
                    if not isinstance(arg, dict) or not event.get("data"):
                        continue
                    channel = arg.get("channel")
                    if channel in (CONSTANTS.WS_ACCOUNT_CHANNEL, CONSTANTS.WS_POSITIONS_CHANNEL):
                        snapshots.append(event)
                        continue
                    # Forward orders promptly. The tracker deduplicates overlapping fills by trade ID.
                    if channel != CONSTANTS.WS_ORDERS_CHANNEL:
                        continue
                await self._process_event_message(event, queue)
        if pending:
            raise ConnectionError("OKX private socket ended before subscriptions were confirmed.")

    async def _subscribe_channels(self, websocket_assistant: WSAssistant):
        pass  # unused

    async def _connected_websocket_assistant(self) -> WSAssistant:
        pass  # unused
