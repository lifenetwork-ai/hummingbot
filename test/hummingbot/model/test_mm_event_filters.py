from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from hummingbot.model.admin_store import _cursor
from hummingbot.model.bot_state import BotState
from hummingbot.model.mm_event import MMEvent, session_events


@pytest.fixture
def history():
    engine = create_engine("sqlite://")
    BotState.__table__.create(engine)
    MMEvent.__table__.create(engine)
    now = datetime.now(timezone.utc)
    with engine.begin() as connection:
        connection.execute(MMEvent.__table__.insert(), [
            dict(id=i, bot_id='bot', session_id='session', event_key=f'filter-fixture-{i}',
                 event_type='session_created' if i == 1 else 'step_changed' if i <= 12 else 'guard_changed',
                 source='scheduler' if i <= 12 else 'observer', generation=0,
                 control_version=1, payload={}, created_at=now)
            for i in range(1, 43)
        ])
    try:
        yield SimpleNamespace(engine=engine, bot_id='bot')
    finally:
        engine.dispose()


def test_exclude_event_type_before_pagination_and_bind_cursor(history):
    expected = session_events(history, 'session', exclude_event_type='guard_changed')['items']
    assert len(expected) == 12

    first = session_events(history, 'session', limit=10, exclude_event_type='guard_changed')
    assert first['history_complete'] and first['next_cursor']
    second = session_events(history, 'session', limit=10, exclude_event_type='guard_changed', cursor=first['next_cursor'])
    assert second['history_complete'] and second['next_cursor'] is None
    assert len(first['items']) == 10 and len(second['items']) == 2
    assert [row['id'] for row in first['items'] + second['items']] == list(range(12, 0, -1))
    assert first['items'] + second['items'] == expected
    assert session_events(history, 'session', event_type='step_changed', exclude_event_type='guard_changed')['items']
    assert not session_events(history, 'session', source='observer', exclude_event_type='guard_changed')['items']
    assert session_events(history, 'session', exclude_event_type='session_created')['history_complete']

    for filters in ({}, {'exclude_event_type': 'step_changed'}):
        with pytest.raises(ValueError, match='changed history filters'):
            session_events(history, 'session', cursor=first['next_cursor'], **filters)
    with pytest.raises(ValueError, match='Invalid session event filters'):
        session_events(history, 'session', event_type='guard_changed', exclude_event_type='guard_changed')

    # A cursor created before this field was introduced remains valid.
    old_first = session_events(history, 'session', limit=10)
    old_scope = dict(bot_id=history.bot_id, session_id='session', event_type=None, source=None)
    old_cursor = _cursor('mm_events', old_scope, [old_first['items'][-1]['id']])
    assert old_first['next_cursor'] == old_cursor
    assert session_events(history, 'session', cursor=old_cursor)['items']
    with pytest.raises(ValueError, match='changed history filters'):
        session_events(history, 'session', exclude_event_type='guard_changed', cursor=old_cursor)


@pytest.mark.parametrize('filters', [
    {'exclude_event_type': ''},
    {'exclude_event_type': 'a' * 65},
    {'event_type': 'guard_changed', 'exclude_event_type': 'guard_changed'},
])
def test_invalid_exclusion_rejected_at_api_and_store(history, filters):
    from pydantic import ValidationError

    from hummingbot.cli.admin_models import MMEventsQuery

    with pytest.raises(ValidationError):
        MMEventsQuery(**filters)
    with pytest.raises(ValueError):
        session_events(history, 'session', **filters)


def test_query_model_supports_optional_exclude_filter():
    from hummingbot.cli.admin_models import MMEventsQuery

    assert MMEventsQuery().exclude_event_type is None
    assert MMEventsQuery(exclude_event_type='guard_changed').model_dump()['exclude_event_type'] == 'guard_changed'
