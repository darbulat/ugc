"""Authenticated Mini App result list and assignment actions."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import Field

from ugc_bot.application.native_principal_ports import (
    AuthenticatedMessengerPrincipal,
)
from ugc_bot.miniapp.principal import SignedMiniAppRequest


class PublicationResultsList(SignedMiniAppRequest):
    assignment_id: UUID | None = None
    manager_order_id: UUID | None = None


class PublicationResultSubmit(SignedMiniAppRequest):
    url: str = Field(min_length=1, max_length=2048)


class PublicationResultDecision(SignedMiniAppRequest):
    decision: Literal["accepted", "problem"]
    reason: str | None = Field(default=None, max_length=500)


def create_publication_results_router(resolve_principal):  # noqa: C901
    router = APIRouter(prefix="/publication-results")

    async def context(request, response, body):
        response.headers["Cache-Control"] = "no-store"
        service = request.app.state.dispatcher.get(
            "publication_results_service"
        )
        if service is None or body.platform != "telegram":
            raise HTTPException(404, "publication_results_unavailable")
        principal = await resolve_principal(
            request, body.init_data, platform=body.platform
        )
        if not isinstance(principal, AuthenticatedMessengerPrincipal):
            raise HTTPException(401, "financial_session_invalid")
        return service, principal

    @router.post("/list")
    async def read(
        request: Request, response: Response, body: PublicationResultsList
    ):
        service, principal = await context(request, response, body)
        try:
            async with service.transactions.transaction() as session:
                return await service.list(
                    principal,
                    assignment_id=body.assignment_id,
                    manager_order_id=body.manager_order_id,
                    session=session,
                )
        except PermissionError:
            raise HTTPException(404, "publication_result_not_found") from None
        except ValueError:
            raise HTTPException(403, "publication_result_forbidden") from None

    @router.post("/{assignment_id}/submit")
    async def submit(
        request: Request,
        response: Response,
        assignment_id: UUID,
        body: PublicationResultSubmit,
    ):
        service, principal = await context(request, response, body)
        try:
            async with service.transactions.transaction() as session:
                return await service.submit(
                    assignment_id,
                    body.url,
                    principal=principal,
                    session=session,
                )
        except PermissionError:
            raise HTTPException(403, "publication_result_forbidden") from None
        except ValueError as error:
            status = 422 if error.args == ("invalid_publication_url",) else 409
            raise HTTPException(
                status, "publication_result_not_saved"
            ) from None

    @router.post("/{assignment_id}/review")
    async def review(
        request: Request,
        response: Response,
        assignment_id: UUID,
        body: PublicationResultDecision,
    ):
        service, principal = await context(request, response, body)
        try:
            async with service.transactions.transaction() as session:
                return await service.review(
                    assignment_id,
                    principal,
                    body.decision,
                    body.reason,
                    session=session,
                )
        except PermissionError:
            raise HTTPException(403, "publication_result_forbidden") from None
        except ValueError:
            raise HTTPException(409, "publication_result_not_saved") from None

    return router
