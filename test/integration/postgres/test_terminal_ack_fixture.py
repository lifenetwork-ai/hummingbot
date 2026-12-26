"""Database barriers for the LIFE simulator's order transitions."""
import json
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, insert, text, update

from hummingbot.model.db_migration.postgres.runner import bootstrap_postgres
from hummingbot.model.order import Order
from scripts.test_e2e_offline import life_quotes_recorded, terminal_cancel_batch_recorded


def test_life_transitions_wait_for_exact_durable_quotes(pg_engine):
    bootstrap_postgres(pg_engine, auto_migrate=True)
    live = [dict(clOrdId='one', ordId='101', instId='LIFE-USDT', side='buy', state='live'),
            dict(clOrdId='two', ordId='102', instId='LIFE-USDT-SWAP', side='sell', state='live')]

    def sql(statement):
        with pg_engine.connect() as connection:
            return json.dumps(connection.execute(text(statement)).scalar_one())

    harness = SimpleNamespace(sql=sql, ledger=lambda: {'orders': live})

    def recorded():
        return life_quotes_recorded(harness, 2)

    def change(**fields):
        with pg_engine.begin() as db:
            db.execute(update(Order).where(Order.id == 'one').values(**fields))

    def create(identity, market, status, exchange_id=None):
        with pg_engine.begin() as db:
            db.execute(insert(Order).values(
                id=identity, config_file_path='life_mm_profiles.yaml', strategy='v2_with_controllers',
                market=market, symbol='LIFE-USDT', base_asset='LIFE', quote_asset='USDT',
                creation_timestamp=1000, order_type='LIMIT_MAKER', amount=1, price=Decimal('.1'),
                leverage=1, last_status=status, last_update_timestamp=1001,
                exchange_order_id=exchange_id, creation_pending=exchange_id is None))

    create('one', 'okx', 'PendingBuy')
    create('two', 'okx_perpetual', 'SellOrderCreated', '102')
    assert not recorded()  # Already live on both markets, before the Spot ACK commit.
    change(creation_pending=False, last_status='BuyOrderCreated')
    assert not recorded()
    change(exchange_order_id='101')
    assert recorded()
    change(symbol='BTC-USDT')
    assert not recorded()
    live[0]['instId'] = 'BTC-USDT'
    assert recorded()  # The intervening legacy PMM session quotes BTC.
    change(symbol='LIFE-USDT')
    live[0]['instId'] = 'LIFE-USDT'
    for field, wrong in [('clOrdId', 'replacement'), ('ordId', '999'), ('side', 'sell'),
                         ('instId', 'LIFE-USDT-SWAP'), ('state', 'canceled')]:
        original = live[0][field]
        live[0][field] = wrong
        assert not recorded(), field
        live[0][field] = original
    create('older', 'okx', 'OrderCancelled', '103')
    assert recorded()
    create('replacement', 'okx', 'PendingBuy')
    assert not recorded()
    for row in live:
        row['state'] = 'canceled'
    assert not life_quotes_recorded(harness, 0)  # Venue withdrawal precedes recorder completion.
    with pg_engine.begin() as db:
        db.execute(update(Order).values(last_status='OrderCancelled', creation_pending=False))
    assert life_quotes_recorded(harness, 0)


@pytest.mark.parametrize('damage', [None, 'pending', 'missing_exchange_id', 'wrong_exchange_id',
                                    'not_canceled', 'wrong_market', 'missing_order'])
def test_terminal_cancel_batch_is_independent_of_unrelated_pending_intents(pg_engine, damage):
    bootstrap_postgres(pg_engine, auto_migrate=True)
    batch = [dict(clOrdId='one', ordId='101', instId='LIFE-USDT'),
             dict(clOrdId='two', ordId='102', instId='LIFE-USDT-SWAP')]
    with pg_engine.begin() as connection:
        for identity, market, exchange_id, pending in (('one', 'okx', '101', False),
                                                       ('two', 'okx_perpetual', '102', False),
                                                       ('replacement', 'okx', None, True)):
            connection.execute(insert(Order).values(
                id=identity, config_file_path='life_mm_profiles.yaml', strategy='v2_with_controllers',
                market=market, symbol='LIFE-USDT', base_asset='LIFE', quote_asset='USDT',
                creation_timestamp=1000, order_type='LIMIT_MAKER', amount=Decimal('1'), price=Decimal('.1'),
                leverage=1, last_status='OrderIntent' if pending else 'OrderCancelled',
                last_update_timestamp=1001, exchange_order_id=exchange_id, creation_pending=pending))
        changes = {'pending': {'creation_pending': True}, 'missing_exchange_id': {'exchange_order_id': None},
                   'wrong_exchange_id': {'exchange_order_id': 'foreign'}, 'not_canceled': {'last_status': 'BuyOrderCreated'},
                   'wrong_market': {'market': 'other'}}
        if damage == 'missing_order':
            connection.execute(delete(Order).where(Order.id == 'one'))
        elif damage:
            connection.execute(update(Order).where(Order.id == 'one').values(**changes[damage]))

    def sql(statement):
        with pg_engine.connect() as connection:
            return str(connection.execute(text(statement)).scalar_one())

    assert terminal_cancel_batch_recorded(SimpleNamespace(sql=sql), batch) is (damage is None)
