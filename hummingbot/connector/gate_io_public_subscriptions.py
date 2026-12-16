"""Gate.io public pair subscriptions shared by spot and perpetual books."""
import asyncio

from hummingbot.core.web_assistant.connections.data_types import WSJSONRequest
from hummingbot.core.web_assistant.ws_assistant import WSAssistant


class GateIoPublicSubscriptions:
    _trades_channel: str
    _book_channel: str

    def _pair_channels(self, symbol):
        return ((self._trades_channel, [symbol]), (self._book_channel, [symbol, "100ms"]))

    async def _send_pair_channel(self, ws, event, channel, payload):
        await ws.send(WSJSONRequest(payload={
            "time": int(self._time()), "channel": channel, "event": event, "payload": payload,
        }))

    async def _subscribe_channels(self, ws: WSAssistant):
        try:
            for trading_pair in self._trading_pairs:
                symbol = await self._connector.exchange_symbol_associated_to_pair(trading_pair=trading_pair)
                for channel, payload in self._pair_channels(symbol):
                    await self._send_pair_channel(ws, "subscribe", channel, payload)
                self.logger().info("Subscribed to public order book and trade channels...")
        except Exception:
            self.logger().error("Unexpected error occurred subscribing to order book data streams.")
            raise

    async def _undo_pair_subscription(self, ws, attempted):
        # The exchange may have received even the write that was cancelled.
        # Never unwind on a replacement connection.
        try:
            async with asyncio.timeout(5):
                for channel, payload in attempted:
                    await self._send_pair_channel(ws, "unsubscribe", channel, payload)
        except Exception:
            self.logger().warning("Could not unwind Gate.io channels. Closing the affected socket.", exc_info=True)
            try:
                async with asyncio.timeout(5):
                    await ws.disconnect()
            except Exception:
                self.logger().warning("Could not close the affected Gate.io socket.", exc_info=True)

    async def subscribe_to_trading_pair(self, trading_pair: str) -> bool:
        ws = self._ws_assistant
        if ws is None:
            self.logger().warning(f"Cannot subscribe to {trading_pair}: WebSocket not connected")
            return False

        attempted = []
        try:
            symbol = await self._connector.exchange_symbol_associated_to_pair(trading_pair=trading_pair)
            for channel, payload in self._pair_channels(symbol):
                if ws is not self._ws_assistant:
                    return False
                attempted.append((channel, payload))
                await self._send_pair_channel(ws, "subscribe", channel, payload)
            if ws is not self._ws_assistant:
                return False
            self.add_trading_pair(trading_pair)
            self.logger().info(f"Subscribed to {trading_pair} order book and trade channels")
            return True
        except Exception:
            self.logger().exception(f"Error subscribing to {trading_pair}")
            return False
        finally:
            if attempted and trading_pair not in self._trading_pairs:
                await self._undo_pair_subscription(ws, attempted)

    async def unsubscribe_from_trading_pair(self, trading_pair: str) -> bool:
        ws = self._ws_assistant
        if ws is None:
            self.logger().warning(f"Cannot unsubscribe from {trading_pair}: WebSocket not connected")
            return False
        try:
            symbol = await self._connector.exchange_symbol_associated_to_pair(trading_pair=trading_pair)
            for channel, payload in self._pair_channels(symbol):
                if ws is not self._ws_assistant:
                    return False
                await self._send_pair_channel(ws, "unsubscribe", channel, payload)
            if ws is not self._ws_assistant:
                return False
            self.remove_trading_pair(trading_pair)
            self.logger().info(f"Unsubscribed from {trading_pair} order book and trade channels")
            return True
        except Exception:
            self.logger().exception(f"Error unsubscribing from {trading_pair}")
            return False
