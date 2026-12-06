import asyncio
from itertools import count

from hummingbot.connector.exchange.okx.okx_web_utils import iter_websocket_events
from hummingbot.core.web_assistant.connections.data_types import WSJSONRequest


class OkxPublicSubscriptions:
    """Correlate public subscription replies without competing with the market data reader."""

    _PUBLIC_SUBSCRIPTION_TIMEOUT = 5

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._public_subscription_start = asyncio.Lock()
        self._public_subscription_ids = count(1)
        self._public_subscription_replies = {}

    async def _listen_on_connected_websocket(self, ws):
        await self._run_subscription_reader(self._read_with_subscription_replies(ws), self._subscribe_channels(ws))

    async def _process_websocket_messages(self, websocket_assistant):
        async for event in iter_websocket_events(websocket_assistant):
            await self._process_websocket_event(event, websocket_assistant)

    async def _read_with_subscription_replies(self, ws):
        try:
            await self._process_websocket_messages(websocket_assistant=ws)
        finally:
            if self._ws_assistant is ws:
                self._subscriptions_ready.clear()
                self._ws_assistant = None
            for socket, _, _, reply in self._public_subscription_replies.values():
                if socket is ws and not reply.done():
                    reply.set_exception(ConnectionError("OKX public WebSocket closed before subscription confirmation"))

    async def _change_public_subscriptions(self, ws, operation, groups, *, mark_attempted=None, unwinding=False):
        requests = {str(next(self._public_subscription_ids)): args for args in groups if args}
        if not requests:
            return
        pending = {(request_id, arg["channel"], arg["instId"]) for request_id, args in requests.items() for arg in args}
        reply = asyncio.get_running_loop().create_future()
        for request_id in requests:
            self._public_subscription_replies[request_id] = (ws, operation, pending, reply)
        try:
            async with asyncio.timeout(self._PUBLIC_SUBSCRIPTION_TIMEOUT):
                for request_id, args in requests.items():
                    if reply.done():
                        await reply
                    if ws is not self._ws_assistant or (not unwinding and asyncio.current_task().cancelling()):
                        raise ConnectionError("OKX public WebSocket changed during subscription")
                    payload = {"id": request_id, "op": operation, "args": args}
                    await self._send_public_subscription_request(ws, payload, mark_attempted)
                if ws is not self._ws_assistant:
                    raise ConnectionError("OKX public WebSocket changed before subscription confirmation")
                await reply
        finally:
            for request_id in requests:
                del self._public_subscription_replies[request_id]
            if not reply.done():
                reply.cancel()
            elif not reply.cancelled():
                reply.exception()

    async def _send_public_subscription_request(self, ws, payload, mark_attempted):
        if mark_attempted is not None:
            mark_attempted()
        await ws.send(WSJSONRequest(payload=payload))

    async def _unwind_public_subscription(self, ws, args, trading_pair):
        try:
            # The add may have been cancelled after OKX applied one of its requests.
            await self._change_public_subscriptions(ws, "unsubscribe", [args], unwinding=True)
        except (Exception, asyncio.CancelledError) as error:
            self._retire_unconfirmed_subscription(ws, trading_pair)
            if isinstance(error, asyncio.CancelledError):
                raise

    async def _unsubscribe_public_pair(self, ws, args, trading_pair):
        attempted = asyncio.Event()
        confirmed = False
        try:
            await self._change_public_subscriptions(ws, "unsubscribe", [args], mark_attempted=attempted.set)
            confirmed = ws is self._ws_assistant and not asyncio.current_task().cancelling()
            return confirmed
        finally:
            if attempted.is_set() and not confirmed:
                # Retain the local pair and let the new socket restore its channels.
                self._retire_unconfirmed_subscription(ws, trading_pair)

    def _retire_unconfirmed_subscription(self, ws, trading_pair):
        if self._retire_subscription_reader(ws):
            self.logger().warning("Reconnecting the OKX public socket after incomplete unsubscribe for %s", trading_pair)

    async def _process_message_for_unknown_channel(self, event_message, websocket_assistant):
        request_id = event_message.get("id")
        if isinstance(request_id, str) and request_id in self._public_subscription_replies:
            ws, operation, pending, reply = self._public_subscription_replies[request_id]
            if ws is not websocket_assistant or reply.done():
                return
            event = event_message.get("event")
            if event == "error":
                code = event_message.get("code")
                code = code if isinstance(code, str) and code.isascii() and code.isdigit() and len(code) <= 8 else "unknown"
                reply.set_exception(RuntimeError(f"OKX rejected public {operation} (code {code})"))
            elif event == operation:
                arg = event_message.get("arg")
                if isinstance(arg, dict) and isinstance(arg.get("channel"), str) and isinstance(arg.get("instId"), str):
                    pending.discard((request_id, arg["channel"], arg["instId"]))
                    if not pending:
                        reply.set_result(None)
            return
        await super()._process_message_for_unknown_channel(event_message, websocket_assistant)
