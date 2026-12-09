"""Pay through an order-specific link without a messenger session."""

from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import UUID4, BaseModel, Field

from ugc_bot.application.errors import OrderCreationError
from ugc_bot.application.payment_alerts import payment_issue
from ugc_bot.infrastructure.db.legal_evidence import OFFER_VERSION
from ugc_bot.legal import explicit_for, offer_link, offer_required

router = APIRouter(prefix="/browser-payment")
_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


class PaymentLink(BaseModel):
    token: UUID4
    service: Literal["consultation"] | None = None


class StartPayment(PaymentLink):
    email: str = Field(max_length=254)
    offer_version: str | None = Field(default=None, max_length=32)


def _checkout(request: Request, body: PaymentLink):
    name = (
        "consultation_checkout"
        if body.service == "consultation"
        else "browser_checkout"
    )
    return getattr(request.app.state, name, None)


async def _offer_subject(request, checkout, body):
    state = request.app.state
    config = getattr(state, "config", None)
    if body.service or not explicit_for(config, None):
        return None
    dispatcher = getattr(state, "dispatcher", {})
    evidence = dispatcher.get("legal_evidence")
    if evidence is None:
        return None
    user_id, order_id = await checkout.legal_subject(body.token)
    if await offer_required(config, evidence, user_id, None):
        return user_id, order_id, evidence
    return None


async def _status(request, checkout, body):
    if checkout is None:
        return JSONResponse({"state": "unavailable"}, headers=_HEADERS)
    try:
        view = await checkout.buyer_view(body.token)
        if view.get("state") in {
            "available",
            "failed",
            "canceled",
        } and await _offer_subject(request, checkout, body):
            view = view | {
                "offer_version_required": OFFER_VERSION,
                "offer_url": offer_link(request.app.state.config),
            }
    except LookupError:
        view = {"state": "unavailable"}
    return JSONResponse(view, headers=_HEADERS)


@router.post("/status")
async def browser_payment_status(request: Request, body: PaymentLink):
    checkout = _checkout(request, body)
    return await _status(request, checkout, body)


@router.post("/help")
async def browser_payment_help(request: Request, body: PaymentLink):
    checkout = _checkout(request, body)
    if checkout is not None:
        try:
            _, order_id = await checkout.legal_subject(body.token)
        except LookupError:
            pass
        else:
            payment_issue(order_id, "buyer_report")
    return JSONResponse({}, headers=_HEADERS)


@router.post("/start")
async def browser_payment_start(request: Request, body: StartPayment):
    checkout = _checkout(request, body)
    if checkout is not None:
        try:
            subject = await _offer_subject(request, checkout, body)
            if subject is not None:
                user_id, order_id, evidence = subject
                if body.offer_version != OFFER_VERSION:
                    return JSONResponse(
                        {"error": "Примите оферту перед оплатой."},
                        status_code=409,
                        headers=_HEADERS,
                    )
                await evidence.record(
                    user_id,
                    "offer",
                    OFFER_VERSION,
                    "browser_payment",
                    str(order_id),
                )
            await checkout.start(body.token, body.email)
        except LookupError:
            return JSONResponse({"state": "unavailable"}, headers=_HEADERS)
        except OrderCreationError as exc:
            if str(exc) == "browser_receipt_email_required":
                return JSONResponse(
                    {"error": "Укажите корректный email для чека."},
                    status_code=422,
                    headers=_HEADERS,
                )
            if str(exc) not in {
                "telegram_payment_pending",
                "order_not_payable",
                "browser_payment_quote_not_unpaid",
                "browser_payment_paused",
            }:
                return JSONResponse({"state": "unavailable"}, headers=_HEADERS)
    return await _status(request, checkout, body)
