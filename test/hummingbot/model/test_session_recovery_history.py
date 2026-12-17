from datetime import datetime, timezone
from unittest.mock import patch

from sqlalchemy import create_engine

from hummingbot.model.bot_state import BotState
from hummingbot.model.mm_event import ORDER_RECOVERY_SOURCE, MMEvent, record_transition, session_recovery_history


def test_recovery_links_are_recorded_with_successor_creation():
    before = dict(id="old", status="stopped", request={}, generation=2, profile_id="sideways")
    after = dict(id="new", status="preparing", request={}, generation=0, profile_id="sideways",
                 config_hash="hash", catalogue={})
    with patch("hummingbot.model.mm_event.append_event") as append:
        record_transition(None, "bot", before, after, 4, source=ORDER_RECOVERY_SOURCE)
    created, linked = [call.kwargs for call in append.call_args_list]
    assert created["event_type"] == "session_created"
    assert created["payload"]["previous_session_id"] == before["id"]
    assert linked["event_type"] == "recovery_session_linked"
    assert linked["session"]["id"] == before["id"]
    assert linked["payload"] == {"next_session_id": after["id"]}
    with patch("hummingbot.model.mm_event.append_event") as append:
        record_transition(None, "bot", before, after, 4, source="admin_api")
    assert append.call_count == 1
    assert append.call_args.kwargs["event_type"] == "session_created"


def test_recovery_history_is_scoped_to_bot_source_sessions_and_version():
    engine = create_engine("sqlite://")
    BotState.__table__.create(engine)
    MMEvent.__table__.create(engine)
    events = [
        ("our-bot", "old", "stop_requested", ORDER_RECOVERY_SOURCE, 2, {}),
        ("our-bot", "new", "session_created", ORDER_RECOVERY_SOURCE, 4, {"previous_session_id": "old"}),
        ("our-bot", "old", "recovery_session_linked", ORDER_RECOVERY_SOURCE, 4, {"next_session_id": "new"}),
        ("our-bot", "manual", "session_created", "admin_api", 5, {"previous_session_id": "new"}),
        ("our-bot", "new", "stop_requested", "admin_api", 6, {}),
        ("other-bot", "new", "stop_requested", ORDER_RECOVERY_SOURCE, 2, {}),
    ]
    with engine.begin() as connection:
        connection.execute(MMEvent.__table__.insert(), [
            dict(id=i, bot_id=bot, session_id=session, event_type=event, source=source, control_version=version,
                 payload=payload, event_key=str(i), created_at=datetime.now(timezone.utc), generation=0)
            for i, (bot, session, event, source, version, payload) in enumerate(events, start=1)
        ])
        assert session_recovery_history(connection, "our-bot", ("old",)) == {
            "old": {"stopped_by_recovery": True, "recovery_next_session_id": "new"},
        }
        assert session_recovery_history(connection, "our-bot", ("old", "new", "manual")) == {
            "old": {"stopped_by_recovery": True, "recovery_next_session_id": "new"},
            "new": {"started_by_recovery": True, "recovery_previous_session_id": "old"},
        }
    engine.dispose()
