"""роуты публичной настройки виджета."""

import logging
import re
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..knowledge import (
    DuplicateDomainError,
    domain_matches,
    hostname_from_origin,
    is_consultation_only_service,
    phrasebook_value_to_text,
)
from ..models import WidgetBootstrapResponse
from ..utils.page_path import normalize_page
from .analytics import _check_track_rate_limit


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/widget", tags=["widget"])


WIDGET_EVENT_TYPES = {
    "impression": "widget_impression",
    "chat-opened": "chat_opened",
    # записались сами, мимо чата: нажали «Позвонить в клинику» или «Написать в Telegram»
    "contact-call": "contact_call_clicked",
    "contact-telegram": "contact_telegram_clicked",
    # приглашение у кнопки чата: показали и что нажали — работает ли оно вообще
    "teaser-shown": "teaser_shown",
    "teaser-price": "teaser_price_clicked",
    "teaser-booking": "teaser_booking_clicked",
    # карточка быстрой записи: на каком шаге останавливаются — по переписке этого не видно,
    # выбор дня и ввод номера ничего не отправляют, пока не нажата кнопка
    "booking-card-shown": "booking_card_shown",
    "booking-card-day": "booking_card_day_picked",
    "booking-card-phone": "booking_card_phone_started",
    "booking-card-sent": "booking_card_sent",
    "chat-booking-shown": "chat_booking_shown",
    "chat-booking-clicked": "chat_booking_clicked",
    "chat-booking-opened": "chat_booking_opened",
    "chat-booking-returned": "chat_booking_returned",
    "idle-reminder-shown": "idle_reminder_shown",
    "idle-reminder-callback": "idle_reminder_callback_clicked",
    "idle-reminder-later": "idle_reminder_later_clicked",
}
VISITOR_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
# поисковые и служебные роботы тоже выполняют скрипты и накручивали бы «посетителей»
BOT_USER_AGENT_PATTERN = re.compile(r"bot|crawl|spider|slurp|headless|lighthouse", re.IGNORECASE)


class WidgetEventRequest(BaseModel):
    company_id: str = Field(min_length=1, max_length=64)
    kind: str
    session_id: str = Field(default="", max_length=128)
    visitor_id: str = Field(default="", max_length=64)
    page: str = Field(default="", max_length=2000)


def check_origin(origin: str | None, company_domains: list[str], dev_mode: bool) -> bool:
    if not origin:
        return dev_mode

    hostname = hostname_from_origin(origin)
    if not hostname:
        return False

    if dev_mode and hostname in {"localhost", "127.0.0.1", "0.0.0.0"}:
        return True

    return any(domain_matches(hostname, domain) for domain in company_domains)


def _page_teaser(knowledge_base, phrasebook: dict, page: str) -> str:
    """приглашение под страницу: свой текст страницы, иначе по её услугам; страница вне связки — пусто."""

    entry = knowledge_base.page_entry(normalize_page(page)) if page else None
    if entry is None:
        return ""
    if entry.teaser_title:
        return entry.teaser_title
    services = [service for service in map(knowledge_base.find_service_by_id, entry.service_ids) if service is not None]
    if not services:
        return ""
    if all("гинеколог" in f"{service.name} {service.category}".lower() for service in services):
        return phrasebook_value_to_text(phrasebook.get("teaser_gynecology"))
    # «Консультации: подскажу цену и запишу» звучит коряво — у страниц про приём врача свой текст
    if len(services) == 1 and is_consultation_only_service(services[0]):
        return phrasebook_value_to_text(phrasebook.get("teaser_consultation"))
    if len(services) == 1:
        template = phrasebook_value_to_text(phrasebook.get("teaser_one_service"))
        # в названиях из прайса бывают переносы строк и двойные пробелы
        return template.replace("{service}", " ".join((entry.price_focus_title or services[0].name).split()))
    return phrasebook_value_to_text(phrasebook.get("teaser_several_services"))


@router.get("/bootstrap", response_model=WidgetBootstrapResponse)
async def bootstrap_widget(
    request: Request,
    company_id: Optional[str] = Query(default=None, min_length=1),
    x_company_id: Optional[str] = Header(default=None),
    page: Optional[str] = Query(default=None, max_length=500),
) -> WidgetBootstrapResponse:
    resolver = request.app.state.knowledge_base_resolver
    origin = request.headers.get("origin") or request.headers.get("referer")
    resolved_company_id = company_id or x_company_id

    if not resolved_company_id:
        try:
            resolved_company_id = resolver.find_tenant_by_domain(origin)
        except DuplicateDomainError as error:
            logger.warning("duplicate domain: %s matched %s", error.domain, error.company_ids)
            raise HTTPException(status_code=409, detail="Duplicate domain configuration") from error
        if not resolved_company_id:
            raise HTTPException(status_code=404, detail="Unknown company")

    try:
        knowledge_base = resolver.get(resolved_company_id, fallback=False)
    except KeyError as error:
        raise HTTPException(status_code=404, detail="Unknown company") from error

    company = knowledge_base.company
    if not check_origin(origin, company.allowed_domains, request.app.state.settings.dev_mode):
        raise HTTPException(status_code=403, detail="Domain not allowed")

    phrasebook = resolver.phrasebook(company.company_id)
    greeting = phrasebook_value_to_text(phrasebook.get("greeting"))

    return WidgetBootstrapResponse(
        company_id=company.company_id,
        company_name=company.company_name,
        city=company.city,
        website_url=company.website_url,
        telegram_url=company.telegram_url,
        privacy_policy_url=company.privacy_policy_url,
        features=resolver.widget_features(company.company_id),
        widget_config=resolver.widget_config(company.company_id),
        greeting=greeting,
        quick_faq=knowledge_base.quick_faq,
        teaser_title=_page_teaser(knowledge_base, phrasebook, page or ""),
    )


@router.post("/event")
async def track_widget_event(payload: WidgetEventRequest, request: Request) -> dict:
    """сигналы воронки («виджет загружен», «чат открыт») идут по тому же пути, что и загрузка
    виджета: адреса вида /api/analytics/track/… блокировщики рекламы режут первыми."""

    event_type = WIDGET_EVENT_TYPES.get(payload.kind)
    if event_type is None:
        raise HTTPException(status_code=400, detail="Unknown event kind")
    if not request.app.state.knowledge_base_resolver.client_exists(payload.company_id):
        raise HTTPException(status_code=404, detail="Unknown company")
    _check_track_rate_limit(request)
    if BOT_USER_AGENT_PATTERN.search(request.headers.get("user-agent", "")):
        return {"ok": True}

    metadata: dict[str, str] = {}
    if VISITOR_ID_PATTERN.fullmatch(payload.visitor_id):
        metadata["visitor_id"] = payload.visitor_id
    page = normalize_page(payload.page)
    if page:
        metadata["page"] = page
    await request.app.state.analytics_service.track_event(
        company_id=payload.company_id,
        session_id=payload.session_id,
        event_type=event_type,
        metadata=metadata,
    )
    return {"ok": True}
