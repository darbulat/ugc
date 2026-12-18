"""Private contact incidents. No dependencies from matching or accounting."""

import sqlalchemy as sa

from ugc_bot.infrastructure.db.base import Base

TIME = sa.DateTime(timezone=True)
CASES = sa.Table(
    "creator_contact_checks",
    Base.metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("order_id", sa.Uuid, nullable=False),
    sa.Column("creator_id", sa.Uuid, nullable=False),
    sa.Column("client_id", sa.Uuid, nullable=False),
    sa.Column("source", sa.String(10), nullable=False),
    sa.Column("opened_at", TIME, nullable=False),
    sa.Column("note", sa.String(500)),
    sa.Column("noted_at", TIME),
    sa.Column("creator_answer", sa.String(10)),
    sa.Column("creator_at", TIME),
    sa.Column("early_no_at", TIME),
    sa.Column("outcome", sa.String(16)),
    sa.Column("closed_at", TIME),
    sa.UniqueConstraint("creator_id", "order_id"),
    sa.CheckConstraint("source IN ('admin','client')"),
    sa.CheckConstraint("creator_answer IN ('replied','refused')"),
    sa.CheckConstraint(
        "outcome IN ('resolved','refused','no_answer','timeout')"
    ),
)
JOBS = sa.Table(
    "creator_contact_notices",
    Base.metadata,
    sa.Column("case_id", sa.ForeignKey(CASES.c.id), primary_key=True),
    sa.Column("kind", sa.String(12), primary_key=True),
    sa.Column("due_at", TIME, nullable=False),
    sa.Column("claimed_at", TIME),
    sa.Column("sent_at", TIME),
    sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
    sa.Column("retry_at", TIME),
    sa.Column("sending", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("errors", sa.Text),
    sa.Column("alert_at", TIME),
    sa.Column("alert_attempts", sa.Integer, nullable=False, server_default="0"),
    sa.Column("alert_sent_at", TIME),
    sa.CheckConstraint("kind IN ('warn','early','final','refused')"),
)
sa.Index(
    "ix_contact_notices_due",
    JOBS.c.due_at,
    postgresql_where=JOBS.c.claimed_at.is_(None),
)


# Only previous versions. Live feedback continues to use its original tables.
PAST_FEEDBACK = sa.Table(
    "creator_past_feedback",
    Base.metadata,
    sa.Column("id", sa.BigInteger, primary_key=True),
    sa.Column("creator_id", sa.Uuid, nullable=False, index=True),
    sa.Column("order_id", sa.Uuid, nullable=False),
    sa.Column("recorded_at", TIME, nullable=False),
    sa.Column("score", sa.SmallInteger),
    sa.Column("comment", sa.Text),
)
