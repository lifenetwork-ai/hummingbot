import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import ClientResponseError

from hummingbot.cli.credential_cleanup_runtime import CleanupExchangeRuntime
from hummingbot.cli.credential_disconnect import disconnect_error_code
from hummingbot.connector.credential_adapters import CredentialAdapterError


def runtime():
    connector = SimpleNamespace(name="okx_perpetual", client_order_id_prefix="HB", in_flight_orders={},
                                trading_rules={"BTC-USDT": SimpleNamespace(min_order_size=Decimal("0.001"), min_notional_size=Decimal(0))},
                                quantize_order_amount=lambda **kwargs: kwargs["amount"], cancel_all=AsyncMock(),
                                _api_get=AsyncMock(return_value={"code": "0", "data": [{"instId": "BTC-USDT-SWAP", "last": "100"}]}))
    core = SimpleNamespace(connector_manager=SimpleNamespace(connectors={"okx_perpetual": connector}),
                           trade_fill_db=SimpleNamespace(assert_persistence_healthy=Mock()))
    owner = SimpleNamespace(owner_uuid="owner", generation=1, _open_orders=AsyncMock(return_value=[]), _refresh_orders=AsyncMock(),
                            check_owner=Mock(return_value=dict(database_now=1000, control_version=2)), connectors=core.connector_manager.connectors)
    host = SimpleNamespace(hb=SimpleNamespace(trading_core=core), owner=owner)
    store = SimpleNamespace()
    instance = CleanupExchangeRuntime(host, store)
    instance.initialized = True
    return instance, connector


@pytest.mark.asyncio
async def test_prepared_cleanup_publishes_native_engine_status_without_a_strategy(monkeypatch):
    from hummingbot.cli.credential_cleanup_runtime import CLEANUP_CONFIG
    from hummingbot.cli.service_availability import ServiceAvailability
    from hummingbot.cli.service_observations import ServiceObservations
    from hummingbot.client.config.client_config_map import ClientConfigMap
    from hummingbot.core.data_type.common import PositionMode
    from hummingbot.core.trading_core import TradingCore

    core = TradingCore(ClientConfigMap(), enable_gateway_monitor=False)
    connector = SimpleNamespace(
        trading_pair_symbol_map_ready=lambda: True, trading_rules={}, get_all_balances=lambda: {},
        _fetch_account_position_mode=AsyncMock(return_value=PositionMode.HEDGE),
        _perpetual_trading=SimpleNamespace(set_position_mode=Mock()))
    core.connector_manager = SimpleNamespace(connectors={'okx_perpetual': connector}, get_status=lambda: {})
    monkeypatch.setattr('hummingbot.core.trading_core.SQLConnectionManager.get_trade_fills_instance', Mock())
    recorder = Mock()
    monkeypatch.setattr('hummingbot.core.trading_core.MarketsRecorder', recorder)
    observations, availability = ServiceObservations(), ServiceAvailability()
    captured = []

    async def initialize_markets(markets):
        core.initialize_markets_recorder()
        captured.append(observations.capture(core, owner, availability))

    async def start_clock():
        core._is_running = True
        return True

    core.initialize_markets, core.start_clock = initialize_markets, start_clock
    owner = SimpleNamespace(owner_uuid='owner', generation=1, _mutate_recovery=Mock())
    host = SimpleNamespace(hb=SimpleNamespace(trading_core=core), owner=owner,
                           stop_core=AsyncMock(return_value=True), detach_credential_readers=AsyncMock(),
                           managed_credentials=SimpleNamespace(reload_cleanup=AsyncMock(return_value={'okx_perpetual': 3})))
    store = SimpleNamespace(disconnect_snapshot=Mock(return_value={
        'state': {'recovery_state': {}, 'control_version': 7},
        'positions': [], 'orders': [], 'tracking_states': []}))
    instance = CleanupExchangeRuntime(host, store)
    await instance.prepare({'id': 'disconnect'})
    captured.append(observations.capture(core, owner, availability))

    assert availability.snapshot()['incidents'] == []
    for value in captured:
        assert not value['reporting_unavailable']
        assert value['engine']['strategy_name'] is None
        assert value['engine']['strategy_type'] is None
        assert value['engine']['strategy_file_name'] == CLEANUP_CONFIG
        assert value['engine']['strategy_running'] is False
        assert value['engine']['markets_recorder_active'] is True
    assert captured[-1]['engine']['clock_running'] is True
    assert core.strategy is None and instance.initialized
    assert owner.allow_new_orders is False and owner.cleanup_operation_id == 'disconnect'
    assert core.markets_recorder.cleanup_operation_id == 'disconnect'
    # Existing recorder fallback retains the cleanup configuration identity;
    # there is no executable strategy and no new recorder/identity mechanism.
    assert recorder.call_args.args[2:4] == (CLEANUP_CONFIG, CLEANUP_CONFIG)


@pytest.mark.asyncio
async def test_cleanup_restores_orders_from_their_own_configuration_checkpoints():
    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
    from hummingbot.core.data_type.common import OrderType, TradeType
    from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState

    instance, _ = runtime()
    exchange = OkxExchange('', '', '', trading_pairs=['BTC-USDT'], trading_required=False)
    exchange.trading_pair_symbol_map_ready = Mock(return_value=True)
    exchange._trading_rules['BTC-USDT'] = object()
    instance.core.connector_manager.connectors = {'okx': exchange}
    instance.core.initialize_markets = AsyncMock()
    instance.core.start_clock = AsyncMock(return_value=True)
    instance.core.markets_recorder = SimpleNamespace()
    instance.host.stop_core = AsyncMock(return_value=True)
    instance.host.detach_credential_readers = AsyncMock()
    instance.host.managed_credentials = SimpleNamespace(reload_cleanup=AsyncMock(return_value={'okx': 1}))
    instance.owner._mutate_recovery = Mock()
    orders, states = [], []
    for identity, config, native_id in [('current-a', 'profile-a.yml', '101'), ('current-b', 'profile-b.yml', '102')]:
        order = InFlightOrder(identity, 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('.1'), 100,
                              Decimal('100'), exchange_order_id=native_id, initial_state=OrderState.OPEN)
        orders.append(dict(id=identity, config_file_path=config, market='okx', symbol=order.trading_pair, amount=order.amount,
                           exchange_order_id=native_id, creation_pending=False))
        states.append(dict(config_file_path=config, market='okx', saved_state={identity: order.to_json()}))
    states[1]['saved_state']['current-a'] = dict(states[0]['saved_state']['current-a'], exchange_order_id='17')
    instance.store.disconnect_snapshot = Mock(return_value=dict(state=dict(recovery_state={}, control_version=1),
                                                                orders=orders, tracking_states=states, positions=[]))
    await instance.prepare({'id': 'disconnect'})
    assert {identity: order.exchange_order_id for identity, (_, order) in instance.orders.items()} == {
        'current-a': '101', 'current-b': '102'}


def test_native_engine_status_still_rejects_an_unknown_strategy():
    from hummingbot.client.config.client_config_map import ClientConfigMap
    from hummingbot.core.trading_core import TradingCore

    core = TradingCore(ClientConfigMap(), enable_gateway_monitor=False)
    core.strategy_name = 'missing_cleanup_review_strategy'
    with pytest.raises(ValueError, match='Unknown strategy: missing_cleanup_review_strategy'):
        core.get_status()


@pytest.mark.asyncio
async def test_unknown_recovered_order_keeps_disconnect_waiting_for_proof():
    from hummingbot.connector.okx_order_status import OKXOrderNotFoundError

    instance, connector = runtime()
    order = SimpleNamespace(client_order_id='uncertain-original', is_open=True)
    instance.orders = {order.client_order_id: (connector, order)}
    instance.owner._open_orders = AsyncMock(return_value=[])
    connector.cancel_all = AsyncMock()
    instance.owner._refresh_orders.side_effect = OKXOrderNotFoundError('51603')
    with pytest.raises(CredentialAdapterError, match='cleanup_orders_pending') as error:
        await instance.cancel_orders()
    assert error.value.status == 503
    assert instance.orders[order.client_order_id][1] is order


@pytest.mark.asyncio
async def test_unknown_orders_block_completion_without_canceling_their_ids():
    instance, connector = runtime()
    order = SimpleNamespace(client_order_id="HB-known", is_open=False)
    instance.orders = {"HB-known": (connector, order)}
    instance.owner._open_orders.return_value = [dict(clOrdId="HB-unknown", ordId="45", instId="BTC-USDT-SWAP", instType="SWAP")]
    with pytest.raises(CredentialAdapterError, match="cleanup_unknown_orders"):
        await instance.cancel_orders()
    connector.cancel_all.assert_awaited_once()
    assert set(instance.orders) == {"HB-known"}


@pytest.mark.asyncio
async def test_uncloseable_residual_is_not_rounded_to_zero_or_submitted():
    instance, connector = runtime()
    connector.quantize_order_amount = lambda **kwargs: Decimal(0)
    connector.buy = Mock()
    connector.sell = Mock()
    with pytest.raises(CredentialAdapterError, match="cleanup_uncloseable_residual"):
        await instance.close_position(dict(id="held", side="BUY", trading_pair="BTC-USDT", amount=Decimal("0.00000001")),
                                      dict(id="disconnect", affected_versions={"okx_perpetual": 1}))
    connector.buy.assert_not_called()
    connector.sell.assert_not_called()


@pytest.mark.asyncio
async def test_close_uses_existing_connector_market_close_with_scoped_authority():
    from hummingbot.core.cleanup_authority import current_cleanup_scope
    from hummingbot.core.data_type.common import OrderType, PositionAction
    instance, connector = runtime()
    order = SimpleNamespace(client_order_id="close", is_open=False, executed_amount_base=Decimal("0.1"), is_failure=False)

    def close(*args, **kwargs):
        scope = current_cleanup_scope()
        assert scope.operation_id == "disconnect" and scope.position_side == "LONG"
        assert kwargs["position_action"] == PositionAction.CLOSE and kwargs["order_type"] == OrderType.MARKET
        connector.in_flight_orders["close"] = order
        return "close"

    connector.sell = Mock(side_effect=close)
    connector.buy = Mock()
    await instance.close_position(dict(id="held", side="BUY", trading_pair="BTC-USDT", amount=Decimal("0.1")),
                                  dict(id="disconnect", affected_versions={"okx_perpetual": 1}))
    connector.sell.assert_called_once()
    connector.buy.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('ticker', [
    {'code': '50011', 'data': [{'instId': 'BTC-USDT-SWAP', 'last': '100'}]},
    {'code': '0', 'data': []},
    {'code': '0', 'data': [{'instId': 'ETH-USDT-SWAP', 'last': '100'}]},
    {'code': '0', 'data': [{'instId': 'BTC-USDT-SWAP', 'last': '100'}] * 2},
    *[{'code': '0', 'data': [{'instId': 'BTC-USDT-SWAP', 'last': price}]}
      for price in ('0', '-1', 'NaN', 'Infinity', 'invalid')],
    {'code': '0'},
], ids=['exchange_error', 'empty', 'wrong_pair', 'ambiguous_pair', 'zero', 'negative', 'nan', 'infinity',
        'invalid_decimal', 'missing_data'])
async def test_untrusted_cleanup_price_never_submits_or_leaks_close_authority(ticker):
    from hummingbot.core.cleanup_authority import current_cleanup_scope
    instance, connector = runtime()
    connector._api_get.return_value = ticker
    connector.buy, connector.sell = Mock(), Mock()
    with pytest.raises(CredentialAdapterError, match='cleanup_price_unavailable'):
        await instance.close_position(dict(id='held', side='BUY', trading_pair='BTC-USDT', amount=Decimal('.1')),
                                      dict(id='disconnect', affected_versions={'okx_perpetual': 1}))
    connector.buy.assert_not_called()
    connector.sell.assert_not_called()
    instance.owner.check_owner.assert_not_called()
    assert current_cleanup_scope() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [asyncio.TimeoutError(), OSError('offline transport failure')],
                         ids=['timeout', 'transport'])
async def test_cleanup_ticker_dependency_failure_has_safe_error_and_no_submission(failure):
    instance, connector = runtime()
    connector._api_get.side_effect = failure
    connector.buy, connector.sell = Mock(), Mock()
    with pytest.raises(CredentialAdapterError, match='cleanup_price_unavailable'):
        await instance.close_position(dict(id='held', side='BUY', trading_pair='BTC-USDT', amount=Decimal('.1')),
                                      dict(id='disconnect', affected_versions={'okx_perpetual': 1}))
    connector.buy.assert_not_called()
    connector.sell.assert_not_called()


@pytest.mark.asyncio
async def test_owner_loss_during_ticker_read_blocks_close_before_authority_is_installed():
    from hummingbot.core.cleanup_authority import current_cleanup_scope
    instance, connector = runtime()
    instance.owner.check_owner.side_effect = RuntimeError('owner lost while awaiting ticker')
    connector.buy, connector.sell = Mock(), Mock()
    with pytest.raises(RuntimeError, match='owner lost'):
        await instance.close_position(dict(id='held', side='BUY', trading_pair='BTC-USDT', amount=Decimal('.1')),
                                      dict(id='disconnect', affected_versions={'okx_perpetual': 1}))
    connector._api_get.assert_awaited_once()
    connector.buy.assert_not_called()
    connector.sell.assert_not_called()
    assert current_cleanup_scope() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('side', ['BUY', 'SELL'])
async def test_terminal_partial_close_waits_for_reconciliation_without_resubmitting(side):
    from hummingbot.core.cleanup_authority import current_cleanup_scope
    instance, connector = runtime()
    order = SimpleNamespace(client_order_id='partial', is_open=False, executed_amount_base=Decimal('.04'))

    def partial(**kwargs):
        assert current_cleanup_scope().amount == Decimal('.1')
        connector.in_flight_orders['partial'] = order
        return 'partial'

    connector.buy, connector.sell = Mock(side_effect=partial), Mock(side_effect=partial)
    with pytest.raises(CredentialAdapterError, match='cleanup_orders_pending'):
        await instance.close_position(dict(id='held', side=side, trading_pair='BTC-USDT', amount=Decimal('.1')),
                                      dict(id='disconnect', affected_versions={'okx_perpetual': 1}))
    assert connector.buy.call_count + connector.sell.call_count == 1
    assert instance.orders['partial'] == (connector, order)
    instance.owner._refresh_orders.assert_awaited_once()
    assert current_cleanup_scope() is None


@pytest.mark.parametrize('saved_status', ['FAILED', 'FILLED', 'CANCELED', 'PENDING_CANCEL'])
def test_recovered_unknown_submission_is_tracked_for_readback_without_sending_again(saved_status):
    from hummingbot.connector.client_order_tracker import ClientOrderTracker
    from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType
    from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState

    class Connector:
        name = "okx_perpetual"
        current_timestamp = 1000

        def __init__(self):
            self._order_tracker = ClientOrderTracker(self)

        def restore_tracking_states(self, states):
            self._order_tracker.restore_tracking_states(states)

        @property
        def in_flight_orders(self):
            return self._order_tracker.active_orders

    connector = Connector()
    order = InFlightOrder(client_order_id="unknown-close", trading_pair="BTC-USDT", order_type=OrderType.MARKET,
                          trade_type=TradeType.SELL, amount=Decimal("0.1"), price=Decimal("100"), creation_timestamp=1000,
                          position=PositionAction.CLOSE, initial_state=OrderState[saved_status])
    if saved_status == 'FILLED':
        order.update_exchange_order_id('venue-close')
        order.executed_amount_base = order.amount
    saved = order.to_json()
    restored = CleanupExchangeRuntime.restore_orders(connector, {order.client_order_id: saved}, {
        order.client_order_id: dict(creation_pending=True, amount=Decimal("0.1"), symbol="BTC-USDT")})
    result = restored[order.client_order_id]
    assert result.current_state == OrderState.PENDING_CREATE
    assert result.exchange_order_id == order.exchange_order_id and result.executed_amount_base == order.executed_amount_base
    assert saved["last_state"] == str(OrderState[saved_status].value)


@pytest.mark.asyncio
async def test_cancel_ack_without_terminal_readback_does_not_count_as_cleanup(monkeypatch):
    instance, connector = runtime()
    order = SimpleNamespace(client_order_id='HB-known', is_open=True)
    instance.orders = {'HB-known': (connector, order)}
    times = iter([0, 0, 16])
    monkeypatch.setattr('hummingbot.cli.credential_cleanup_runtime.time', SimpleNamespace(monotonic=lambda: next(times)))
    with pytest.raises(CredentialAdapterError, match='cleanup_orders_pending'):
        await instance.cancel_orders()
    assert connector.cancel_all.await_count == 1
    instance.owner._refresh_orders.assert_awaited_once()


@pytest.mark.asyncio
async def test_cleanup_cancels_open_residual_below_the_fill_tolerance(monkeypatch):
    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
    from hummingbot.core.data_type.common import OrderType, TradeType
    from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState

    instance, _ = runtime()
    exchange = OkxExchange('', '', '', trading_pairs=['LIFE-USDT'], trading_required=False)
    instance.core.connector_manager.connectors = {'okx': exchange}
    order = InFlightOrder('known-order', 'LIFE-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('1000000'), 100,
                          Decimal('.01'), exchange_order_id='100', initial_state=OrderState.PARTIALLY_FILLED)
    order.executed_amount_base = order.amount - Decimal('.0001')
    assert order.is_done and order.is_open
    exchange._order_tracker.start_tracking_order(order)
    instance.orders = {order.client_order_id: (exchange, order)}
    instance.owner._open_orders.side_effect = [[dict(clOrdId=order.client_order_id, ordId='100', instId='LIFE-USDT')], []]
    exchange._place_cancel = AsyncMock(return_value=True)

    async def refresh(connector, orders):
        if exchange._place_cancel.await_count:
            order.current_state = OrderState.CANCELED

    instance.owner._refresh_orders.side_effect = refresh
    times = iter([0, 0, 16])
    monkeypatch.setattr('hummingbot.cli.credential_cleanup_runtime.time', SimpleNamespace(monotonic=lambda: next(times)))
    await instance.cancel_orders()
    exchange._place_cancel.assert_awaited_once_with(order.client_order_id, order)
    assert order.current_state == OrderState.CANCELED


@pytest.mark.asyncio
async def test_cleanup_price_read_uses_registered_native_throttle_and_requested_instrument():
    from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
    from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_web_utils import get_rest_api_limit_id_for_endpoint
    instance, connector = runtime()
    native = OkxPerpetualDerivative(okx_perpetual_api_key='offline-key', okx_perpetual_secret_key='offline-secret',
                                    okx_perpetual_passphrase='offline-pass', trading_pairs=['BTC-USDT'])

    async def throttled_get(path_url, **kwargs):
        async with native._throttler.execute_task(get_rest_api_limit_id_for_endpoint('GET', path_url)):
            return dict(code='0', data=[dict(instId='LIFE-USDT-SWAP', last='.1'), dict(instId='BTC-USDT-SWAP', last='100')])

    connector._api_get = throttled_get
    order = SimpleNamespace(client_order_id='close', is_open=False, executed_amount_base=Decimal('.1'))

    def close(**kwargs):
        assert kwargs['price'] == Decimal('100')
        connector.in_flight_orders['close'] = order
        return 'close'

    connector.sell = Mock(side_effect=close)
    await instance.close_position(dict(id='held', side='BUY', trading_pair='BTC-USDT', amount=Decimal('.1')),
                                  dict(id='disconnect', affected_versions={'okx_perpetual': 1}))
    connector.sell.assert_called_once()


@pytest.mark.asyncio
async def test_cleanup_poll_defers_terminal_rereads_until_pending_orders_finish(monkeypatch):
    instance, connector = runtime()
    fast = SimpleNamespace(client_order_id='fast', is_open=True)
    slow = SimpleNamespace(client_order_id='slow', is_open=True)
    already_done = SimpleNamespace(client_order_id='done', is_open=False)
    instance.orders = {o.client_order_id: (connector, o) for o in (fast, slow, already_done)}
    reads = []

    async def refresh(client, orders):
        order, = orders
        reads.append(order.client_order_id)
        order.is_open = order is slow and reads.count('slow') < 3

    instance.owner._refresh_orders.side_effect = refresh
    monkeypatch.setattr('hummingbot.cli.credential_cleanup_runtime.asyncio.sleep', AsyncMock())
    await instance.cancel_orders()
    # Terminal entries get the first read and one final reconciliation, never
    # another read on every intervening pending-order poll.
    assert reads.count('done') == reads.count('fast') == 2
    assert reads.count('slow') == 3
    assert set(instance.orders) == {'fast', 'slow', 'done'}
    instance.core.trade_fill_db.assert_persistence_healthy.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('slow_market', ['okx', 'okx_perpetual'])
async def test_cleanup_open_orders_timeout_does_not_delay_peer_cancellation(slow_market):
    instance, perpetual = runtime()
    spot = SimpleNamespace(name='okx', client_order_id_prefix='HB', cancel_all=AsyncMock())
    instance.core.connector_manager.connectors = markets = {'okx': spot, 'okx_perpetual': perpetual}
    peer_cancelled = asyncio.Event()

    async def peer_cancel(*args, **kwargs):
        peer_cancelled.set()

    async def open_orders(connector):
        if connector.name == slow_market:
            await asyncio.wait_for(peer_cancelled.wait(), 2)
            raise TimeoutError('open-order read timed out')
        return []

    for name, connector in markets.items():
        if name != slow_market:
            connector.cancel_all.side_effect = peer_cancel
    instance.owner._open_orders.side_effect = open_orders

    with pytest.raises(TimeoutError, match='open-order read timed out'):
        await instance.cancel_orders()

    for connector in markets.values():
        connector.cancel_all.assert_awaited_once_with(5, ignore_fill_total=True)
    instance.core.trade_fill_db.assert_persistence_healthy.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('check', ['initial', 'final'])
async def test_cleanup_reports_peer_credential_rejection_over_spot_timeout(check):
    instance, perpetual = runtime()
    spot = SimpleNamespace(name='okx', client_order_id_prefix='HB', cancel_all=AsyncMock())
    instance.core.connector_manager.connectors = {'okx': spot, 'okx_perpetual': perpetual}

    async def open_orders(connector):
        if check == 'final' and not connector.cancel_all.await_count:
            return []
        if connector is spot:
            raise TimeoutError('open-order read timed out')
        raise ClientResponseError(None, (), status=401)

    instance.owner._open_orders.side_effect = open_orders

    with pytest.raises(ClientResponseError) as rejected:
        await instance.cancel_orders()

    assert disconnect_error_code(rejected.value) == 'exchange_credentials_rejected'
    spot.cancel_all.assert_awaited_once_with(5, ignore_fill_total=True)
    assert perpetual.cancel_all.await_count == int(check == 'final')
    instance.core.trade_fill_db.assert_persistence_healthy.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('incomplete', [
    {'instId': 'BTC-USDT-SWAP', 'ordId': ''},
    {'instId': '', 'ordId': '45'},
])
async def test_cleanup_cannot_treat_an_unidentifiable_venue_order_as_absent(incomplete):
    from hummingbot.core.bot_ownership import BotOwnership
    from hummingbot.core.order_submission_guard import SubmissionBlocked

    instance, connector = runtime()
    instance.owner._open_orders = BotOwnership._open_orders
    connector._api_get.side_effect = [
        {'code': '0', 'data': []},
        {'code': '0', 'data': [dict(incomplete, clOrdId='', state='live')]},
    ]
    instance.owner.cleanup_operation_id = 'disconnect'
    instance.store.disconnect_matches_native_orders = Mock(return_value=False)

    with pytest.raises(SubmissionBlocked, match='Open-order reconciliation'):
        await instance.cancel_orders()

    instance.store.disconnect_matches_native_orders.assert_not_called()
    instance.core.trade_fill_db.assert_persistence_healthy.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['initial', 'final'])
async def test_cleanup_blocks_when_the_open_order_instrument_type_conflicts(phase):
    from hummingbot.core.bot_ownership import BotOwnership

    instance, connector = runtime()
    instance.owner._open_orders = BotOwnership._open_orders
    conflict = {'code': '0', 'data': [dict(instId='BTC-USDT', instType='SWAP', ordId='45',
                                           clOrdId='HB-unresolved', state='live')]}
    connector._api_get.side_effect = [{'code': '0', 'data': []}, conflict] if phase == 'final' else [conflict, conflict]

    with pytest.raises(CredentialAdapterError, match='cleanup_order_identity_mismatch'):
        await instance.cancel_orders()

    assert connector.cancel_all.await_count == int(phase == 'final')
    instance.core.trade_fill_db.assert_persistence_healthy.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('last_page', ['replay', 'newer', 'older', 'empty'])
async def test_cleanup_validates_the_cursor_before_accepting_a_short_page(last_page):
    from hummingbot.core.bot_ownership import BotOwnership
    from hummingbot.core.order_submission_guard import SubmissionBlocked

    instance, connector = runtime()
    instance.owner._open_orders = BotOwnership._open_orders
    instance.owner.cleanup_operation_id = 'disconnect'
    instance.store.disconnect_matches_native_orders = Mock(return_value=False)
    first = [dict(instId='BTC-USDT-SWAP', ordId=str(order_id), clOrdId='') for order_id in range(200, 100, -1)]
    final = {
        'replay': first[:-1],
        'newer': [dict(first[0], ordId='201')],
        'older': [dict(first[-1], ordId='100')],
        'empty': [],
    }[last_page]
    connector._api_get.side_effect = [{'code': '0', 'data': rows} for rows in ([], first, final)]
    if last_page in ('replay', 'newer'):
        with pytest.raises(SubmissionBlocked, match='Open-order pagination'):
            await instance.cancel_orders()
        instance.store.disconnect_matches_native_orders.assert_not_called()
        instance.core.trade_fill_db.assert_persistence_healthy.assert_not_called()
    else:
        await instance.cancel_orders()
        assert len(instance.store.disconnect_matches_native_orders.call_args.args[-1]) == len(first) + len(final)
        instance.core.trade_fill_db.assert_persistence_healthy.assert_called_once()
    assert connector._api_get.await_args.kwargs['params']['after'] == '101'


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['initial', 'final'])
async def test_open_order_rate_limit_keeps_cleanup_retryable(phase):
    from hummingbot.connector.okx_order_status import OKXRateLimitError
    from hummingbot.core.bot_ownership import BotOwnership

    instance, connector = runtime()
    instance.owner._open_orders = BotOwnership._open_orders
    rate_limited = {'code': '50011', 'data': []}
    connector._api_get.side_effect = [{'code': '0', 'data': []}, rate_limited] if phase == 'final' else [rate_limited]

    with pytest.raises(OKXRateLimitError) as limited:
        await instance.cancel_orders()

    assert disconnect_error_code(limited.value) == 'exchange_unavailable'
    instance.core.trade_fill_db.assert_persistence_healthy.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('missing', [False, True], ids=['timeout', 'not-found'])
async def test_cleanup_order_reads_are_bounded_and_keep_progress_after_a_peer_failure(missing):
    from hummingbot.connector.okx_order_status import OKXOrderNotFoundError

    instance, connector = runtime()
    identities = ('slow', 'ready', 'peer', 'queued')
    orders = {identity: SimpleNamespace(client_order_id=identity, is_open=True) for identity in identities}
    instance.orders = {identity: (connector, order) for identity, order in orders.items()}
    release = {identity: asyncio.Event() for identity in identities}
    started = asyncio.Queue()

    async def refresh(client, orders):
        order, = orders
        started.put_nowait(order.client_order_id)
        await release[order.client_order_id].wait()
        if order.client_order_id == 'slow':
            if missing:
                raise OKXOrderNotFoundError()
            raise TimeoutError()
        order.is_open = False

    instance.owner._refresh_orders.side_effect = refresh
    cleanup = asyncio.create_task(instance.cancel_orders())
    try:
        assert {await asyncio.wait_for(started.get(), 2) for _ in range(3)} == set(identities[:3])
        assert started.empty()
        release['ready'].set()
        assert await asyncio.wait_for(started.get(), 2) == 'queued'
        assert not orders['ready'].is_open
        assert not release['slow'].is_set()
    finally:
        for event in release.values():
            event.set()
        with pytest.raises(CredentialAdapterError, match='cleanup_orders_pending'):
            await asyncio.wait_for(cleanup, 2)
    assert orders['slow'].is_open and all(not orders[identity].is_open for identity in identities[1:])
    assert instance.owner._refresh_orders.await_count == len(identities)
    instance.core.trade_fill_db.assert_persistence_healthy.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('final_timeout', [False, True], ids=['late_fill', 'final_read_timeout'])
async def test_cleanup_rechecks_early_terminal_fills_before_reporting_all_orders_verified(monkeypatch, final_timeout):
    instance, connector = runtime()
    fast = SimpleNamespace(client_order_id='fast', is_open=True)
    slow = SimpleNamespace(client_order_id='slow', is_open=True)
    instance.orders = {'fast': (connector, fast), 'slow': (connector, slow)}
    reads, fills_caught_up = [], []

    async def refresh(client, orders):
        order, = orders
        reads.append(order.client_order_id)
        order.is_open = order is not fast and reads.count('slow') < 3
        if order is fast and not slow.is_open:
            if final_timeout:
                raise asyncio.TimeoutError()
            fills_caught_up.append('late partial cancel fill')

    instance.owner._refresh_orders.side_effect = refresh
    monkeypatch.setattr('hummingbot.cli.credential_cleanup_runtime.asyncio.sleep', AsyncMock())
    if final_timeout:
        with pytest.raises(CredentialAdapterError, match='cleanup_orders_pending'):
            await instance.cancel_orders()
        assert not fills_caught_up and set(instance.orders) == {'fast', 'slow'}
        instance.core.trade_fill_db.assert_persistence_healthy.assert_not_called()
    else:
        await instance.cancel_orders()
        assert fills_caught_up == ['late partial cancel fill']
        instance.core.trade_fill_db.assert_persistence_healthy.assert_called_once()
    assert reads == ['fast', 'slow', 'slow', 'slow', 'fast']


@pytest.mark.asyncio
async def test_cleanup_refresh_timeout_preserves_tracking_and_reports_retryable_dependency():
    instance, connector = runtime()
    order = SimpleNamespace(client_order_id='pending', is_open=True)
    instance.orders = {'pending': (connector, order)}
    instance.owner._refresh_orders.side_effect = asyncio.TimeoutError()
    with pytest.raises(CredentialAdapterError, match='cleanup_orders_pending') as error:
        await instance.cancel_orders()
    assert error.value.status == 503
    assert instance.orders == {'pending': (connector, order)}
    instance.core.trade_fill_db.assert_persistence_healthy.assert_not_called()


@pytest.mark.asyncio
async def test_close_readback_timeout_keeps_original_identity_for_recovery():
    from hummingbot.core.cleanup_authority import current_cleanup_scope
    instance, connector = runtime()
    order = SimpleNamespace(client_order_id='close-pending', is_open=True, executed_amount_base=Decimal(0))

    def place(**kwargs):
        connector.in_flight_orders[order.client_order_id] = order
        return order.client_order_id

    connector.sell, connector.buy = Mock(side_effect=place), Mock()
    instance.owner._refresh_orders.side_effect = asyncio.TimeoutError()
    with pytest.raises(CredentialAdapterError, match='cleanup_orders_pending') as error:
        await instance.close_position(dict(id='held', side='BUY', trading_pair='BTC-USDT', amount=Decimal('.1')),
                                      dict(id='disconnect', affected_versions={'okx_perpetual': 1}))
    assert error.value.status == 503 and current_cleanup_scope() is None
    assert instance.orders == {'close-pending': (connector, order)}
    connector.sell.assert_called_once()
    connector.buy.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('exchange_id', [None, 'venue-close'])
@pytest.mark.parametrize('hidden_reads', [1, 2])
async def test_fresh_close_waits_for_rest_visibility_without_another_submission(exchange_id, hidden_reads):
    from hummingbot.connector.okx_order_status import OKXOrderNotFoundError
    from hummingbot.core.cleanup_authority import current_cleanup_scope

    instance, connector = runtime()
    order = SimpleNamespace(client_order_id='same-close', exchange_order_id=exchange_id,
                            is_open=True, executed_amount_base=Decimal(0))

    def place(**kwargs):
        connector.in_flight_orders[order.client_order_id] = order
        return order.client_order_id

    reads = []

    async def refresh(client, orders):
        assert orders == [order]
        reads.append(order.client_order_id)
        if len(reads) <= hidden_reads:
            # Even an acknowledged ID can briefly be absent from REST. A
            # WS completion alone must not bypass the final fill/status proof.
            order.is_open = exchange_id is None
            raise OKXOrderNotFoundError('OKX order does not exist (51603).')
        order.is_open = False
        order.executed_amount_base = Decimal('.1')

    connector.sell, connector.buy = Mock(side_effect=place), Mock()
    instance.owner._refresh_orders.side_effect = refresh
    await instance.close_position(dict(id='held', side='BUY', trading_pair='BTC-USDT', amount=Decimal('.1')),
                                  dict(id='disconnect', affected_versions={'okx_perpetual': 1}))
    assert reads == ['same-close'] * (hidden_reads + 1)
    connector.sell.assert_called_once()
    connector.buy.assert_not_called()
    assert instance.orders == {'same-close': (connector, order)}
    assert current_cleanup_scope() is None
    instance.core.trade_fill_db.assert_persistence_healthy.assert_called_once()


@pytest.mark.asyncio
async def test_fresh_close_rest_absence_expires_original_budget_and_preserves_identity(monkeypatch):
    from hummingbot.connector.okx_order_status import OKXOrderNotFoundError
    from hummingbot.core.cleanup_authority import current_cleanup_scope

    instance, connector = runtime()
    order = SimpleNamespace(client_order_id='same-close', is_open=True, executed_amount_base=Decimal(0))
    clock = [0.0]

    def place(**kwargs):
        connector.in_flight_orders[order.client_order_id] = order
        return order.client_order_id

    async def sleep(delay):
        clock[0] += delay

    connector.sell, connector.buy = Mock(side_effect=place), Mock()
    instance.owner._refresh_orders.side_effect = OKXOrderNotFoundError('OKX order does not exist (51603).')
    monkeypatch.setattr('hummingbot.cli.credential_cleanup_runtime.time', SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr('hummingbot.cli.credential_cleanup_runtime.asyncio.sleep', sleep)
    with pytest.raises(CredentialAdapterError, match='cleanup_orders_pending') as error:
        await instance.close_position(dict(id='held', side='BUY', trading_pair='BTC-USDT', amount=Decimal('.1')),
                                      dict(id='disconnect', affected_versions={'okx_perpetual': 1}))
    assert error.value.status == 503 and 20 <= clock[0] < 20.2
    assert instance.orders == {'same-close': (connector, order)} and current_cleanup_scope() is None
    connector.sell.assert_called_once()
    connector.buy.assert_not_called()
    instance.core.trade_fill_db.assert_persistence_healthy.assert_not_called()


@pytest.mark.asyncio
async def test_fresh_close_does_not_retry_an_unclassified_transport_error():
    instance, connector = runtime()
    order = SimpleNamespace(client_order_id='same-close', is_open=True, executed_amount_base=Decimal(0))

    def place(**kwargs):
        connector.in_flight_orders[order.client_order_id] = order
        return order.client_order_id

    connector.sell = Mock(side_effect=place)
    instance.owner._refresh_orders.side_effect = IOError('unclassified transport error')
    with pytest.raises(IOError, match='unclassified transport error'):
        await instance.close_position(dict(id='held', side='BUY', trading_pair='BTC-USDT', amount=Decimal('.1')),
                                      dict(id='disconnect', affected_versions={'okx_perpetual': 1}))
    instance.owner._refresh_orders.assert_awaited_once()
    connector.sell.assert_called_once()


@pytest.mark.asyncio
async def test_cleanup_each_refresh_uses_only_the_remaining_poll_deadline(monkeypatch):
    instance, connector = runtime()
    orders = [SimpleNamespace(client_order_id=str(i), is_open=True) for i in range(2)]
    instance.orders = {o.client_order_id: (connector, o) for o in orders}
    clock = iter([0, 0, 12])
    monkeypatch.setattr('hummingbot.cli.credential_cleanup_runtime.time', SimpleNamespace(monotonic=lambda: next(clock)))
    actual_wait_for, timeouts = asyncio.wait_for, []

    async def wait_for(awaitable, timeout):
        timeouts.append(timeout)
        return await actual_wait_for(awaitable, timeout)

    async def refresh(client, refreshed):
        refreshed[0].is_open = False

    monkeypatch.setattr('hummingbot.cli.credential_cleanup_runtime.asyncio.wait_for', wait_for)
    instance.owner._refresh_orders.side_effect = refresh
    await instance.cancel_orders()
    assert timeouts == [10, 3]


@pytest.mark.asyncio
async def test_close_waits_for_terminal_status_even_with_full_fills(monkeypatch):
    from hummingbot.core.data_type.common import OrderType, TradeType
    from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState

    instance, connector = runtime()
    order = InFlightOrder('pending', 'BTC-USDT', OrderType.MARKET, TradeType.SELL, Decimal('.1'), 1000,
                          Decimal('100'), exchange_order_id='100', initial_state=OrderState.OPEN)
    order.executed_amount_base = Decimal('.1')
    assert order.is_done and order.is_open
    events = []

    def place(**kwargs):
        connector.in_flight_orders['pending'] = order
        return 'pending'

    async def refresh(client, orders):
        events.append('read')
        if events.count('read') == 2:
            order.current_state = OrderState.FILLED

    async def sleep(delay):
        if delay == .1:
            events.append('poll_wait')

    connector.sell = Mock(side_effect=place)
    instance.owner._refresh_orders.side_effect = refresh
    monkeypatch.setattr('hummingbot.cli.credential_cleanup_runtime.asyncio.sleep', sleep)
    await instance.close_position(dict(id='held', side='BUY', trading_pair='BTC-USDT', amount=Decimal('.1')),
                                  dict(id='disconnect', affected_versions={'okx_perpetual': 1}))
    assert events == ['read', 'poll_wait', 'read']


@pytest.mark.asyncio
async def test_expired_cleanup_poll_budget_does_not_start_another_rest_request(monkeypatch):
    instance, connector = runtime()
    instance.orders = {'pending': (connector, SimpleNamespace(client_order_id='pending', is_open=True))}
    clock = iter([0, 16])
    monkeypatch.setattr('hummingbot.cli.credential_cleanup_runtime.time', SimpleNamespace(monotonic=lambda: next(clock)))
    with pytest.raises(CredentialAdapterError, match='cleanup_orders_pending'):
        await instance.cancel_orders()
    instance.owner._refresh_orders.assert_not_awaited()
    instance.core.trade_fill_db.assert_persistence_healthy.assert_not_called()


@pytest.mark.asyncio
async def test_cleanup_status_read_cancellation_propagates_without_losing_identity():
    instance, connector = runtime()
    instance.orders = {'pending': (connector, SimpleNamespace(client_order_id='pending', is_open=True))}
    instance.owner._refresh_orders.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await instance.cancel_orders()
    assert list(instance.orders) == ['pending']
    instance.core.trade_fill_db.assert_persistence_healthy.assert_not_called()
