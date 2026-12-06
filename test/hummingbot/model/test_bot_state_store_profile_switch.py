from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy.dialects import postgresql

from hummingbot.model.bot_state_store import BotStateStore


@pytest.mark.parametrize('scenario', ['expired_at_row_lock', 'expired_during_history', 'fresh'])
def test_finish_profile_switch_preserves_the_request_when_candles_expire(monkeypatch, scenario):
    deadline = 105
    current = dict(id='current', generation=0, status='running', catalogue={}, expires_at=150)
    pending = dict(version=1, session_id=current['id'], generation=0, queued_at=99,
                   target={'id': 'target', 'generation': 0}, source='operator', principal='test')
    database_now = deadline if scenario == 'expired_at_row_lock' else 100
    row = dict(control_version=1, desired_state='running', mm_session=current,
               recovery_state={'mm_profile_switch': pending}, database_now=database_now)
    selected = MagicMock()
    selected.mappings.return_value.first.return_value = row
    connection = Mock()
    connection.execute.side_effect = [selected, SimpleNamespace(rowcount=int(scenario == 'fresh'))]
    connection.scalar.return_value = deadline
    engine = SimpleNamespace(begin=lambda: nullcontext(connection))
    store = BotStateStore(engine, 'hummingbot')
    history = Mock()
    monkeypatch.setattr('hummingbot.model.mm_event.record_transition', history)

    result = store.finish_profile_switch(owner_uuid='owner', owner_generation=1, target_id='target',
                                         candle_deadline=deadline)

    if scenario == 'expired_at_row_lock':
        assert result is None and connection.execute.call_count == 1
        history.assert_not_called()
        connection.rollback.assert_not_called()
        return

    history.assert_called_once()
    statement = connection.execute.call_args.args[0].compile(dialect=postgresql.dialect())
    assert 'EXTRACT(epoch FROM clock_timestamp()) < ' in str(statement)
    assert deadline in statement.params.values()
    if scenario == 'expired_during_history':
        assert result is None
        connection.rollback.assert_called_once()
    else:
        assert result is True
        connection.rollback.assert_not_called()
