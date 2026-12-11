"""One work result per creator and one notification claim per recipient."""

import sqlalchemy as sa

from ugc_bot.infrastructure.db.base import Base


def _answer_columns(side):
    return (
        sa.Column(f"{side}_answer", sa.String(16)),
        sa.Column(f"{side}_answered_at", sa.DateTime(timezone=True)),
        sa.Column(f"{side}_reason", sa.String(500)),
        sa.Column(f"{side}_rating", sa.SmallInteger),
        sa.CheckConstraint(
            f"{side}_answer IN ('worked','working','not_agreed','problem')",
            name=f"ck_work_result_{side}_answer",
        ),
        sa.CheckConstraint(
            f"({side}_answer IS NULL)=({side}_answered_at IS NULL)",
            name=f"ck_work_result_{side}_answered",
        ),
        sa.CheckConstraint(
            f"{side}_rating BETWEEN 1 AND 5",
            name=f"ck_work_result_{side}_rating",
        ),
    )


WORK_RESULTS = sa.Table(
    "order_work_results",
    Base.metadata,
    sa.Column(
        "order_id", sa.Uuid, sa.ForeignKey("orders.order_id"), primary_key=True
    ),
    sa.Column(
        "creator_id", sa.Uuid, sa.ForeignKey("users.user_id"), primary_key=True
    ),
    sa.Column(
        "financial_assignment_id",
        sa.Uuid,
        sa.ForeignKey("item_assignments.assignment_id"),
        unique=True,
    ),
    sa.Column("url", sa.String(2048)),
    sa.Column("url_saved_at", sa.DateTime(timezone=True)),
    sa.Column("url_saved_by", sa.String(100)),
    *_answer_columns("creator"),
    *_answer_columns("client"),
    sa.CheckConstraint(
        "(url IS NULL)=(url_saved_at IS NULL) AND "
        "(url IS NULL)=(url_saved_by IS NULL)",
        name="ck_work_result_url_source",
    ),
)


WORK_RESULT_NOTICES = sa.Table(
    "order_work_result_notices",
    Base.metadata,
    sa.Column(
        "order_id", sa.Uuid, sa.ForeignKey("orders.order_id"), primary_key=True
    ),
    sa.Column(
        "recipient_id",
        sa.Uuid,
        sa.ForeignKey("users.user_id"),
        primary_key=True,
    ),
    sa.Column("audience", sa.String(8), primary_key=True),
    sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("message_id", sa.BigInteger),
    sa.CheckConstraint(
        "audience IN ('creator','client')",
        name="ck_work_result_notice_audience",
    ),
)
