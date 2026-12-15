"""One persistent registration series per creator, shared by both channels."""

from datetime import datetime, timedelta

import sqlalchemy as sa

from ugc_bot.infrastructure.db.base import Base
from ugc_bot.infrastructure.db.legal_evidence import LEGAL_EVIDENCE
from ugc_bot.infrastructure.db.models import (
    BloggerProfileModel,
    InstagramVerificationCodeModel,
)

ARCHIVE_AFTER = timedelta(days=30)

REMINDERS = sa.Table(
    "creator_registration_reminders",
    Base.metadata,
    sa.Column(
        "user_id",
        sa.Uuid(),
        sa.ForeignKey("blogger_profiles.user_id", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column(
        "history_pending",
        sa.Boolean(),
        nullable=False,
        server_default=sa.false(),
    ),
    sa.Column("first_at", sa.DateTime(timezone=True)),
    sa.Column("first_state", sa.String(12)),
    sa.Column("second_at", sa.DateTime(timezone=True)),
    sa.Column("second_state", sa.String(12)),
    sa.CheckConstraint("(first_at IS NULL) = (first_state IS NULL)"),
    sa.CheckConstraint("(second_at IS NULL) = (second_state IS NULL)"),
    sa.CheckConstraint(
        "second_at IS NULL OR (first_at IS NOT NULL AND "
        "first_state = 'accepted' AND second_at >= first_at)"
    ),
)


def registration_activity():
    """Only registration events extend the window, never an outbound send."""
    p = BloggerProfileModel
    code = InstagramVerificationCodeModel
    evidence = LEGAL_EVIDENCE.c
    latest_code = (
        sa.select(sa.func.max(code.created_at))
        .where(code.user_id == p.user_id)
        .correlate(p)
        .scalar_subquery()
    )
    consent = (
        sa.select(sa.func.max(evidence.recorded_at))
        .where(
            evidence.subject_id == p.user_id, evidence.kind == "registration"
        )
        .correlate(p)
        .scalar_subquery()
    )
    started = (
        sa.select(REMINDERS.c.started_at)
        .where(REMINDERS.c.user_id == p.user_id)
        .correlate(p)
        .scalar_subquery()
    )
    return sa.func.greatest(
        p.created_at, p.agreement_confirmed_at, started, latest_code, consent
    )


def archived_registration(now: datetime):
    p = BloggerProfileModel
    return sa.and_(
        p.user_id.is_not(None),
        sa.or_(p.agreement_confirmed_at.is_(None), p.confirmed.is_not(True)),
        registration_activity() <= now - ARCHIVE_AFTER,
    )
