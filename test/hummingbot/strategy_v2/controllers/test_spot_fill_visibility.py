"""Observe the public book during real tracker writes, before publishing a fill."""
import asyncio
from contextlib import asynccontextmanager, nullcontext
from decimal import Decimal
from test.hummingbot.strategy_v2.controllers.test_quote_guard import observation, order, ready_guard
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import pytest_asyncio

from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.connector.okx_order_status import apply_order_event
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.core.okx_fill_proof import order_evidence, pending_spot_full_fill_ms, spot_fill_handoff_deadline


@pytest_asyncio.fixture
async def writer(monkeypatch):
    exchange = OkxExchange('', '', '', trading_pairs=['LIFE-USDT'])
    tracker = exchange._order_tracker
    tracker.process_order_update = Mock()
    entered, release = asyncio.Event(), asyncio.Event()

    async def commit(*args):
        entered.set()
        await release.wait()
        if recorder.error:
            raise recorder.error
        return object(), None

    recorder = SimpleNamespace(cleanup_operation_id=None, error=None, native_order_activity=nullcontext,
                               native_order_lock=lambda *args, **kwargs: nullcontext(),
                               persist_fill=commit, finish_recorded_fill=Mock(), publish_recorded_order_event=Mock())
    monkeypatch.setattr('hummingbot.connector.client_order_tracker.service_recorder_for', lambda _: recorder)
    try:
        yield SimpleNamespace(exchange=exchange, tracker=tracker, entered=entered, release=release, recorder=recorder)
    finally:
        await exchange._web_assistants_factory.close()


def fill(writer, own, source, **changes):
    row = dict(clOrdId=own.client_order_id, ordId=own.exchange_order_id, instId=own.trading_pair,
               side=own.trade_type.name.lower(), ordType='post_only', tdMode='cash', sz='10', px='100',
               state='filled', accFillSz='10', uTime='1002900', tradeId='7', fillSz='10', fillPx='100',
               fillFee='-.01', fillFeeCcy='LIFE')
    row.update(changes)
    parse = writer.exchange._trade_update_from_fill
    if source == 'ws':
        return apply_order_event(writer.exchange, row, {'filled': OrderState.FILLED}, parse)
    trade = parse(own, dict(row, ts=row['uTime'], fee='-.01', feeCcy=row['fillFeeCcy']))
    if source == 'single':
        return writer.tracker.apply_trade_update(trade)
    if source == 'proof':
        return writer.tracker.persist_proved_trades(writer.recorder, own, [trade])
    return writer.tracker.apply_trade_updates(own, [trade])


@asynccontextmanager
async def writing(writer, coroutine):
    task = asyncio.create_task(coroutine)
    try:
        await asyncio.wait_for(writer.entered.wait(), 2)
        yield task
    finally:
        writer.release.set()
        if not task.cancelled():
            await task


def view(*orders, now=1003, **book):
    return observation(orders, timestamp=now, now=now, **book)


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('source', ['ws', 'rest', 'single', 'proof'])
async def test_quote_guard_stays_ready_while_full_execution_is_being_recorded(writer, side, source):
    guard = ready_guard()
    own = order(side=side, price='100')
    writer.tracker.start_tracking_order(own)
    before = own.to_json()
    assert view(own).detail == 'inconsistent_own_depth'
    async with writing(writer, fill(writer, own, source)):
        sample = view(own)
        assert sample.detail == 'conservative_own_quantity_bound'
        assert guard.evaluate(sample, Decimal(100), 3, sample=True)['ready']
        assert not sample.bootstrap_eligible
        assert own.to_json() == before and own.executed_amount_base == 0 and not own.order_fills
        assert spot_fill_handoff_deadline(own) is None
        writer.recorder.publish_recorded_order_event.assert_not_called()
        writer.tracker.process_order_update.assert_not_called()
        # Another acknowledged order at the same tick must remain independently visible.
        peer = order('peer', side=side, price='100', amount='3', exchange_id='other')
        assert view(own, peer).detail == 'inconsistent_own_depth'
        levels = {'bids': [(100, 10), (99, 20)]} if side == TradeType.BUY else {'asks': [(100, 10), (101, 20)]}
        assert view(own, peer, **levels).market_mid == 100
        assert view(own, **levels).market_mid == 100
        assert view(InFlightOrder.from_json(before)).detail == 'inconsistent_own_depth'
    assert own.executed_amount_base == own.amount and list(own.order_fills) == ['7']
    assert pending_spot_full_fill_ms(own) is None
    writer.recorder.publish_recorded_order_event.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['ws', 'rest'])
async def test_waiting_for_the_recorder_does_not_withdraw_or_release_a_quote(writer, source):
    own = order(price='100')
    writer.tracker.start_tracking_order(own)
    waiting = asyncio.Event()
    lock = asyncio.Lock()

    @asynccontextmanager
    async def queued(*args, **kwargs):
        waiting.set()
        async with lock:
            yield

    writer.recorder.native_order_lock = queued
    async with lock:
        task = asyncio.create_task(fill(writer, own, source))
        try:
            await asyncio.wait_for(waiting.wait(), 2)
            assert view(own).market_mid == 100
            assert not writer.entered.is_set() and not own.order_fills
            assert spot_fill_handoff_deadline(own) is None
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert view(own).detail == 'inconsistent_own_depth'
    assert not writer.entered.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['ws', 'rest'])
@pytest.mark.parametrize('failure', ['cancel', 'write'])
async def test_failed_writer_does_not_leave_an_exemption(writer, source, failure):
    own = order(price='100')
    writer.tracker.start_tracking_order(own)
    before = own.to_json()
    if failure == 'write':
        writer.recorder.error = TimeoutError()
    with pytest.raises(TimeoutError) if failure == 'write' and source == 'rest' else nullcontext():
        async with writing(writer, fill(writer, own, source)) as task:
            assert view(own).market_mid == 100
            if failure == 'cancel':
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
    assert view(own).detail == 'inconsistent_own_depth'
    assert own.to_json() == before
    writer.recorder.publish_recorded_order_event.assert_not_called()
    writer.tracker.process_order_update.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('changes', [
    {'accFillSz': '4'}, {'fillSz': '4'}, {'px': '101'}, {'sz': '11'}, {'ordType': 'limit'},
    {'uTime': '1004001'}, {'uTime': '995000'}, {'fillTime': '995000'},
])
async def test_unproven_private_execution_cannot_hide_missing_depth(writer, changes):
    own = order(price='100')
    writer.tracker.start_tracking_order(own)
    async with writing(writer, fill(writer, own, 'ws', **changes)):
        assert view(own).detail == 'inconsistent_own_depth'


@pytest.mark.asyncio
@pytest.mark.parametrize('conflict', ['id', 'newer', 'disputed', 'unresolved', 'signed_fill', 'canceled'])
async def test_inflight_execution_is_rechecked_against_current_evidence(writer, conflict):
    own = order(price='100')
    writer.tracker.start_tracking_order(own)
    evidence = order_evidence(own)
    async with writing(writer, fill(writer, own, 'rest')) as task:
        assert view(own).market_mid == 100
        assert view(own, now=1014).detail == 'inconsistent_own_depth'
        if conflict == 'id':
            own.exchange_order_id = 'another'
        elif conflict == 'newer':
            own.last_venue_update_ms = 1002950
        elif conflict == 'disputed':
            evidence.conflicts += 1
        elif conflict == 'unresolved':
            evidence.unresolved_ids.add('8')
        elif conflict == 'signed_fill':
            evidence.trades['8'] = writer.exchange._trade_update_from_fill(own, dict(
                instId=own.trading_pair, side='buy', tradeId='8', ordId=own.exchange_order_id,
                fillSz='1', fillPx='100', fee='0', feeCcy='LIFE', ts='1002800'))
        else:
            evidence.observe(dict(ordId=own.exchange_order_id, uTime='1002800'), OrderState.CANCELED, Decimal(0))
        assert view(own).detail == 'inconsistent_own_depth'
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
@pytest.mark.parametrize('second_id', ['7', '8'])
async def test_canceling_concurrent_poll_preserves_only_the_original_write(writer, second_id):
    own = order(price='100')
    writer.tracker.start_tracking_order(own)
    async with writing(writer, fill(writer, own, 'ws')):
        second = asyncio.create_task(fill(writer, own, 'rest', tradeId=second_id))
        try:
            await asyncio.sleep(0)
            assert not second.done()
            assert (view(own).market_mid == 100) is (second_id == '7')
        finally:
            second.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second
        assert view(own).market_mid == 100
    assert list(own.order_fills) == ['7']
    writer.recorder.publish_recorded_order_event.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['active', 'pending'])
async def test_newer_matching_terminal_observation_does_not_interrupt_the_same_fill(writer, phase):
    own = order(price='100')
    writer.tracker.start_tracking_order(own)
    async with writing(writer, fill(writer, own, 'proof')):
        assert view(own).market_mid == 100
        setattr(own, f'_terminal_proof_{phase}', True)
        evidence = order_evidence(own)
        # The exchange updates the order after its final trade matched.
        evidence.observe(dict(ordId=own.exchange_order_id, uTime='1002950'), OrderState.FILLED, own.amount)
        assert view(own).market_mid == 100
        evidence.conflicts += 1
        assert view(own).detail == 'inconsistent_own_depth'
