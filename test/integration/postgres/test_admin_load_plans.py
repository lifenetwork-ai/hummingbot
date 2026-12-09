import time

import pytest
from sqlalchemy import event, text

from hummingbot.model.admin_store import AdminStore
from hummingbot.model.bot_state_store import BotStateStore
from hummingbot.model.db_migration.postgres.io_deadline import bootstrap_io_budget
from hummingbot.model.db_migration.postgres.runner import bootstrap_postgres
from scripts.test_mm_load import seed_history


def nodes(plan):
    yield plan
    for child in plan.get("Plans", []):
        yield from nodes(child)


@pytest.mark.parametrize("table,columns,index", [
    ("orders", "creation_timestamp DESC,id DESC", "idx_orders_creation_timestamp_id"),
    ("trade_fills", "timestamp DESC,market DESC,order_id DESC,exchange_trade_id DESC", "idx_trade_fills_timestamp_market_order_id_exchange_trade_id"),
])
def test_default_all_market_pages_use_bounded_index_order_on_large_history(pg_engine, table, columns, index):
    bootstrap_postgres(pg_engine, auto_migrate=True)

    class Seeder:
        def sql(self, sql):
            with pg_engine.begin() as connection, bootstrap_io_budget(connection, time.monotonic() + 30):
                connection.execute(text("SET LOCAL statement_timeout='30s'"))
                connection.execute(text(sql))
    seed_history(Seeder(), 100000)
    with pg_engine.connect() as connection:
        plan = connection.execute(text(f"EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) SELECT * FROM {table} WHERE market IN ('okx','okx_perpetual') ORDER BY {columns} LIMIT 100")).scalar_one()[0]["Plan"]
    assert index in {node.get("Index Name") for node in nodes(plan)}, plan
    assert not {"Sort", "Seq Scan"} & {node["Node Type"] for node in nodes(plan)}


def test_open_order_page_uses_partial_index_when_closed_history_dominates(pg_engine):
    bootstrap_postgres(pg_engine, auto_migrate=True)

    class Seeder:
        def sql(self, sql):
            with pg_engine.begin() as connection, bootstrap_io_budget(connection, time.monotonic() + 30):
                connection.execute(text("SET LOCAL statement_timeout='30s'"))
                connection.execute(text(sql))

    seed_history(Seeder(), 100000)
    with pg_engine.begin() as db:
        db.execute(text("UPDATE orders SET last_status = 'BuyOrderCreated' WHERE id = 'load-history-2'"))
        db.execute(text("ANALYZE orders"))
    statements = []

    def capture(_db, _cursor, statement, parameters, _context, _many):
        if 'ORDER BY orders.creation_timestamp' in statement:
            statements.append((statement, parameters))

    event.listen(pg_engine, 'before_cursor_execute', capture)
    try:
        page = AdminStore(BotStateStore(pg_engine, 'hummingbot')).orders(market='spot', state='open', limit=30)
    finally:
        event.remove(pg_engine, 'before_cursor_execute', capture)

    assert [item['id'] for item in page['items']] == ['load-history-2']
    assert page['next_cursor'] is None
    statement, parameters = statements[0]
    with pg_engine.connect() as db:
        plan = db.exec_driver_sql('EXPLAIN (ANALYZE, FORMAT JSON) ' + statement, parameters).scalar_one()[0]['Plan']
    assert any(node.get('Index Name') == 'idx_orders_open_creation_timestamp_id' for node in nodes(plan)), plan
    assert not {"Sort", "Seq Scan"} & {node["Node Type"] for node in nodes(plan)}, plan
