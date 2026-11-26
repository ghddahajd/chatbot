"""Запись в переписке и доставка её карточки через существующий Telegram-мост."""

from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from app.booking_analytics import CHAT_BOOKING_STEPS, response_minutes
from app.sessions import SessionStore
from app.telegram_bridge import CLAIM_CALLBACK_PREFIX
from app.telegram_routing import TelegramRouting
from app.ws_manager import ConnectionManager

from .test_booking_tiles import _chat, _set_open


@pytest.fixture
def booking_bridge(test_client, tmp_path, monkeypatch):
    state = test_client.app.state
    bridge = state.telegram_bridge_service
    monkeypatch.setattr(state.session_store, "snapshot_file", tmp_path / "sessions.json")
    monkeypatch.setattr(bridge, "bot_token", "test")
    monkeypatch.setattr(bridge, "routing", TelegramRouting(legacy_group_id="-100123"))
    monkeypatch.setattr(bridge, "pending_file", tmp_path / "pending.jsonl")
    return bridge


def _send_booking(client, session_id):
    response = client.post("/api/chat/message", json={
        "company_id": "rosh_demo", "session_id": session_id,
        "message": "Подобрать время в чате", "book_in_chat": True,
        "booking_day": "Завтра", "request_id": str(uuid4()),
    })
    assert response.status_code == 200, response.text
    return response.json()


def test_day_booking_is_sent_once_and_keeps_context(test_client, booking_bridge, monkeypatch):
    _set_open(test_client, True)
    cards = []

    async def telegram(method, **payload):
        if method == "sendMessage":
            cards.append(payload)
        return {"ok": True}

    monkeypatch.setattr(booking_bridge, "_call", telegram)
    start = _chat(test_client, "Хочу записаться на чистку лица")
    assert start["booking_form"]["chat_booking"] is True
    sid = start["session_id"]
    result = _send_booking(test_client, sid)
    assert result["status"] == "WAITING_OPERATOR"
    assert result["chat_booking"] == "sent"
    assert "Запрос передан администратору" in result["answer"]
    assert "загляните в чат за ответом" in result["answer"]
    assert not result["lead_created"]
    assert _send_booking(test_client, sid)["chat_booking"] == "sent"
    for kind in ("chat-booking-shown", "chat-booking-shown", "chat-booking-clicked"):
        event = test_client.post("/api/widget/event", json={
            "company_id": "rosh_demo", "session_id": sid, "kind": kind,
        })
        assert event.status_code == 200
    analytics = test_client.app.state.analytics_service
    expected = dict.fromkeys(CHAT_BOOKING_STEPS, 0) | {
        "shown": 1, "clicked": 1, "accepted": 1, "delivered": 1,
    }
    assert analytics.conversion_funnel(company_id="rosh_demo")["chat_booking"] == expected
    accepted = [event for event in analytics._events() if event["event_type"] == "chat_booking_accepted"]
    assert len(accepted) == 1
    assert accepted[0]["metadata"] == {"after_hours": False}
    assert len(cards) == 1
    assert all(word in cards[0]["text"] for word in ("Запись в чате", "Чистка лица", "завтра"))
    assert not booking_bridge.pending_count()
    session = test_client.portal.call(booking_bridge.session_store.get, sid)
    session.messages[-1].created_at -= timedelta(minutes=30)
    follow_up = _chat(test_client, "Да, продолжить с ботом", sid)
    assert follow_up["status"] == "WAITING_OPERATOR"
    assert not follow_up["quick_actions"]


def test_sql_chat_booking_counts_dialogs_not_event_rows():
    pytest.importorskip("sqlalchemy")
    from app.storage.postgres_funnel import project_metrics

    expected = dict.fromkeys(CHAT_BOOKING_STEPS, 0) | {"shown": 1, "clicked": 1, "accepted": 1}
    sql_counts = {
        f"chat_booking_{step}": {"rows": 2, "company_sessions": 1}
        for step in ("shown", "clicked", "accepted")
    }
    assert project_metrics(sql_counts, [])["chat_booking"] == expected


def test_median_reply_time_uses_first_reply_and_shift_at_acceptance():
    start = datetime(2026, 11, 24, 10)
    rows = []
    for session, bucket, minutes in (
        ("one", "working_hours", 2), ("two", "working_hours", 6), ("three", "after_hours", 750),
    ):
        rows.extend([
            ("clinic", session, "chat_booking_answered", start + timedelta(minutes=minutes + 10), None),
            ("clinic", session, "chat_booking_accepted", start, bucket),
            ("clinic", session, "chat_booking_answered", start + timedelta(minutes=minutes), None),
        ])
    rows.append(("other-clinic", "one", "chat_booking_answered", start, None))
    assert response_minutes(rows) == {"working_hours": 4.0, "after_hours": 750.0}


def test_night_booking_survives_restart_and_delayed_telegram(test_client, booking_bridge, monkeypatch):
    _set_open(test_client, False)
    state = test_client.app.state
    calls = []
    connected = False

    async def telegram(method, **payload):
        calls.append((method, payload))
        if method == "createForumTopic":
            return {"ok": True, "result": {"message_thread_id": 42}}
        return {"ok": connected, "result": {}}

    monkeypatch.setattr(booking_bridge, "_call", telegram)
    sid = _chat(test_client, "Хочу записаться на чистку лица")["session_id"]
    assert "в рабочее время" in _send_booking(test_client, sid)["answer"]
    assert booking_bridge.pending_count() == 1
    before = state.session_store
    after = SessionStore(before.snapshot_file)
    assert test_client.portal.call(after.restore_from, after.snapshot_file) == 1
    monkeypatch.setattr(state, "session_store", after)
    monkeypatch.setattr(booking_bridge, "session_store", after)
    monkeypatch.setattr(booking_bridge, "ws_manager", ConnectionManager(after))

    session = test_client.portal.call(after.get, sid)
    session.updated_at = datetime.utcnow() - timedelta(days=3)
    assert not test_client.portal.call(after.evict_stale, 86400, 172800)
    connected = True
    assert test_client.portal.call(booking_bridge.resend_pending_cards) == 1
    card = calls[-1][1]
    assert "вне рабочих часов" in card["text"]
    assert card["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == CLAIM_CALLBACK_PREFIX + sid
    test_client.portal.call(booking_bridge._handle_callback_query, {
        "id": "claim", "data": CLAIM_CALLBACK_PREFIX + sid, "from": {"first_name": "Администратор"},
        "message": {"message_id": 1, "chat": {"id": -100123}},
    })
    test_client.portal.call(booking_bridge._handle_message, {
        "chat": {"id": -100123}, "message_thread_id": 42, "text": "Могу предложить понедельник в 11:00",
    })
    test_client.portal.call(booking_bridge._handle_message, {
        "chat": {"id": -100123}, "message_thread_id": 42, "text": "Или после обеда",
    })
    restored = SessionStore()
    test_client.portal.call(restored.restore_from, after.snapshot_file)
    session = test_client.portal.call(restored.get, sid)
    assert session.status.value == "HUMAN_ACTIVE"
    assert session.messages[-1].text == "Или после обеда"
    _chat(test_client, "Утро подойдёт", sid)
    _chat(test_client, "Спасибо", sid)
    for kind in ("chat-booking-opened", "chat-booking-returned", "chat-booking-returned"):
        assert test_client.post("/api/widget/event", json={
            "company_id": "rosh_demo", "session_id": sid, "kind": kind,
        }).status_code == 200
    analytics = state.analytics_service
    totals = analytics.conversion_funnel(company_id="rosh_demo")
    for step in ("accepted", "delivered", "claimed", "answered", "opened", "returned", "continued"):
        assert totals["chat_booking"][step] == 1
    assert totals["chat_booking_reply_minutes"]["after_hours"] is not None
    assert sum(event["event_type"] == "chat_booking_answered" for event in analytics._events()) == 1
    assert sum(event["event_type"] == "chat_booking_continued" for event in analytics._events()) == 1
    session.updated_at = datetime.utcnow() - timedelta(days=8)
    assert [row.session_id for row in test_client.portal.call(restored.evict_stale, 86400, 172800)] == [sid]
