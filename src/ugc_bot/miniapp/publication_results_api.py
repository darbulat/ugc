"""Authenticated Mini App result list and assignment actions."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import Field

from ugc_bot.application.native_principal_ports import (
    AuthenticatedMessengerPrincipal,
)
from ugc_bot.miniapp.principal import SignedMiniAppRequest


class WorkResultsList(SignedMiniAppRequest):
    order_id: UUID | None = None


class WorkResultAnswer(SignedMiniAppRequest):
    answer: Literal["worked", "working", "not_agreed", "problem"] | None = None
    url: str | None = Field(default=None, min_length=1, max_length=2048)
    reason: str | None = Field(default=None, max_length=500)
    rating: int | None = Field(default=None, ge=1, le=5, strict=True)


def create_order_work_results_router(resolve_principal):
    router = APIRouter(prefix="/work-results")

    async def context(request, response, body):
        response.headers["Cache-Control"] = "no-store"
        service = request.app.state.dispatcher.get("order_work_results_service")
        if service is None:
            raise HTTPException(503, "order_work_results_unavailable")
        principal = await resolve_principal(
            request, body.init_data, platform=body.platform
        )
        if not isinstance(principal, AuthenticatedMessengerPrincipal):
            raise HTTPException(401, "financial_session_invalid")
        return service, principal

    @router.post("/list")
    async def listing(
        request: Request, response: Response, body: WorkResultsList
    ):
        service, principal = await context(request, response, body)
        try:
            async with service.transactions.transaction() as session:
                return await service.list(
                    principal, body.order_id, session=session
                )
        except (PermissionError, ValueError):
            raise HTTPException(403, "order_work_result_forbidden") from None

    register_contact_route(router, context)

    @router.post("/{order_id}/{creator_id}/answer")
    async def answer(
        request: Request,
        response: Response,
        order_id: UUID,
        creator_id: UUID,
        body: WorkResultAnswer,
    ):
        service, principal = await context(request, response, body)
        try:
            async with service.transactions.transaction() as session:
                return await service.answer(
                    principal,
                    order_id,
                    creator_id,
                    answer=body.answer,
                    url=body.url,
                    reason=body.reason,
                    rating=body.rating,
                    session=session,
                )
        except PermissionError:
            raise HTTPException(404, "order_work_result_not_found") from None
        except ValueError:
            raise HTTPException(409, "order_work_result_not_saved") from None

    return router


def register_contact_route(router, context):
    @router.post("/{order_id}/{creator_id}/contact")
    async def report_missing_contact(
        request: Request,
        response: Response,
        order_id: UUID,
        creator_id: UUID,
        body: SignedMiniAppRequest,
    ):
        from ugc_bot.application.services.contact_checks import report

        service, principal = await context(request, response, body)
        try:
            return {
                "message": await report(
                    service, order_id, creator_id, principal=principal
                )
            }
        except (ValueError, PermissionError):
            raise HTTPException(403, "contact_unavailable") from None
