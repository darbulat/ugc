"""Server-to-server intake for consent evidence from public website forms."""

import secrets

from fastapi import APIRouter, HTTPException, Request
from pydantic import UUID4, BaseModel, Field

from ugc_bot.infrastructure.db.legal_evidence import REGISTRATION_VERSION

router = APIRouter()


class LeadConsent(BaseModel):
    lead_id: UUID4
    version: str
    form: str = Field(min_length=1, max_length=50)


@router.post("/legal/web-lead")
async def record_web_consent(request: Request, body: LeadConsent):
    key = request.app.state.config.docs.web_consent_key.get_secret_value()
    authorization = request.headers.get("authorization", "")
    if not key or not secrets.compare_digest(
        authorization.encode(), f"Bearer {key}".encode()
    ):
        raise HTTPException(403, "Forbidden")
    if body.version != REGISTRATION_VERSION:
        raise HTTPException(409, "registration_consent_version_mismatch")
    await request.app.state.dispatcher["legal_evidence"].record(
        body.lead_id, "website_lead", body.version, "website", body.form
    )
    return {"ok": True}
