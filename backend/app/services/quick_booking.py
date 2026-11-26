"""карточка «Быстрая запись» в виджете: день и номер в одной карточке вместо двух шагов переписки."""

from __future__ import annotations

from ..booking_analytics import track_step
from ..hours import is_currently_open
from ..knowledge import normalize_text
from ..logging_setup import redact_phones
from ..models import ChatMessageResponse, MessageRole, PendingAction, PolicyAction, PolicyReason, Session, SessionStatus
from ..policy.constants import BOOKING_CONTACT_ALTERNATIVES, BOOKING_DAY_CHOICES, BOOKING_WHEN_TILES
from ..routes.chat_utils import format_quick_actions

PREFERRED_TIME_KEY = "preferred_time"
BOOK_IN_CHAT_TEXT = "Подобрать время в чате"
RETURN_NOTE = "Можете дописать, когда вам удобно прийти. Администратор предложит время здесь — загляните в чат за ответом."


def _chat_booking_bridge(request, company_id):
    state = request.app.state
    bridge = getattr(state, "telegram_bridge_service", None)
    if state.session_store.snapshot_file and bridge and bridge.can_queue_chat_booking(company_id) and (
        state.knowledge_base_resolver.widget_config(company_id).get("quick_booking") == "on"
    ):
        return bridge
    return None


def _booking_summary(session, knowledge_base) -> str:
    draft = session.contact_draft
    service = knowledge_base.find_service_by_id(draft.get("lead_service_id") or session.last_service_id)
    details = []
    if service:
        details.append(f"Услуга: {service.name}")
        price = knowledge_base.find_price_by_service_id(service.id)
        if price and any(price.price_text in msg.text for msg in session.messages[-8:] if msg.role == MessageRole.ASSISTANT):
            details.append(f"Обсудили стоимость: {price.price_text}")
    if preference := draft.get(PREFERRED_TIME_KEY):
        details.append(f"Когда удобно: {preference}")
    recent = [msg.text[:250] for msg in session.messages[-10:] if msg.role == MessageRole.USER
              and msg.text != BOOK_IN_CHAT_TEXT]
    if recent:
        details.append("Из переписки: " + " · ".join(recent[-2:]))
    return redact_phones("\n".join(details))[:850] or "Посетитель хочет подобрать время в переписке."


async def send_chat_booking(request, session: Session, knowledge_base, booking_day: str) -> ChatMessageResponse:
    store = request.app.state.session_store
    bridge = _chat_booking_bridge(request, session.company_id)
    already_waiting = session.chat_booking is not None and session.status == SessionStatus.WAITING_OPERATOR
    new_booking = session.status == SessionStatus.AI_ACTIVE and session.pending_action == PendingAction.BOOKING_CONTACT.value
    if bridge is None or not (already_waiting or new_booking):
        return ChatMessageResponse(
            session_id=session.session_id, status=session.status, action=PolicyAction.CLARIFY,
            answer="Сейчас этот запрос нельзя отправить. Напишите, на какую услугу хотите записаться.",
            chat_booking=session.chat_booking,
        )
    company = knowledge_base.company
    after_hours = not is_currently_open(company.working_hours_schedule, company.timezone)
    if new_booking:
        session = await remember_card_day(store, session, booking_day, company)
        await store.append_message(session.session_id, MessageRole.USER, BOOK_IN_CHAT_TEXT)
        await store.set_chat_booking(session.session_id, "queued")
        await store.checkpoint_chat_booking(session)
        await track_step(request.app.state.analytics_service, session, "accepted", metadata={"after_hours": after_hours})
    if session.chat_booking == "queued":
        await bridge.queue_chat_booking(session, _booking_summary(session, knowledge_base), after_hours=after_hours)
    if after_hours:
        first = "Запрос принят. Администратор ответит в рабочее время."
    elif session.chat_booking == "sent":
        first = "Запрос передан администратору."
    else:
        first = "Запрос сохранён. Передаём его администратору."
    answer = f"{first} {RETURN_NOTE}"
    if not any(msg.kind == "chat_booking" for msg in session.messages):
        await store.append_message(session.session_id, MessageRole.SYSTEM, answer, kind="chat_booking")
    await store.checkpoint_chat_booking(session)
    return ChatMessageResponse(
        session_id=session.session_id, status=session.status, action=PolicyAction.TRANSFER_OPERATOR,
        answer=answer, chat_booking=session.chat_booking,
    )


def day_preference(day_choice: tuple[str, str], company) -> tuple[str, str]:
    """«Когда удобно» для карточки администратору и ключ ответного текста."""

    preference, phrase_key = day_choice
    if phrase_key == "booking_when_today" and not is_currently_open(company.working_hours_schedule, company.timezone):
        # администратор прочитает карточку утром — «сегодня» без пометки было бы двусмысленным
        return "сегодня — запрос пришёл в нерабочее время", "booking_when_today_closed"
    return preference, phrase_key


async def remember_card_day(session_store, session: Session, booking_day: str, company) -> Session:
    """день из карточки пришёл вместе с номером — в «Когда удобно» его кладём до того, как соберётся заявка."""

    day_choice = BOOKING_DAY_CHOICES.get(normalize_text(booking_day))
    if day_choice is None or session.pending_action != PendingAction.BOOKING_CONTACT.value:
        return session
    preference, _ = day_preference(day_choice, company)
    await session_store.update_contact_draft(session.session_id, metadata={PREFERRED_TIME_KEY: preference})
    return await session_store.get(session.session_id) or session


async def attach_form(request, company_id: str, session_id: str, response) -> None:
    """общая форма номера для записи и обратного звонка."""

    if not isinstance(response, ChatMessageResponse) or response.lead_created or response.status != SessionStatus.AI_ACTIVE:
        return
    session = await request.app.state.session_store.get(session_id)
    if session is None or session.pending_action not in {
        PendingAction.BOOKING_CONTACT.value, PendingAction.COLLECT_CONTACT.value,
    }:
        return  # настройки клиента читаются с диска — только когда карточка вообще возможна
    resolver = request.app.state.knowledge_base_resolver
    if resolver.widget_config(company_id).get("quick_booking") != "on":
        return
    knowledge_base = resolver.get(company_id, fallback=False)
    company = knowledge_base.company
    open_now = is_currently_open(company.working_hours_schedule, company.timezone)
    callback = session.pending_action == PendingAction.COLLECT_CONTACT.value
    if callback and not (
        session.last_intent == PolicyReason.CONTACT_PROVIDED.value
        or (not open_now and session.last_intent == PolicyReason.OPERATOR_REQUESTED.value)
    ):
        return
    day_known = bool(str(session.contact_draft.get(PREFERRED_TIME_KEY) or "").strip())
    # отдельного шага «оставьте номер» с этими кнопками в карточке нет — кто не хочет давать номер, звонит сам
    contacts = format_quick_actions(list(BOOKING_CONTACT_ALTERNATIVES), request, knowledge_base)
    response.booking_form = {
        "purpose": "callback" if callback else "booking",
        "days": [] if callback or day_known else list(BOOKING_WHEN_TILES),
        "open_now": open_now,
        "contacts": [action.model_dump() for action in contacts],
    }
    if not callback and _chat_booking_bridge(request, company_id):
        response.booking_form["chat_booking"] = True
