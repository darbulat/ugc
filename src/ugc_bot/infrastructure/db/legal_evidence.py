"""Records of explicit actions on versioned legal documents."""

from datetime import datetime, timezone
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from ugc_bot.infrastructure.db.base import Base

REGISTRATION_VERSION = "ru-consent-5"
OFFER_VERSION = "ru-offer-6"

LEGAL_EVIDENCE = sa.Table(
    "legal_evidence",
    Base.metadata,
    sa.Column("id", sa.Uuid(), primary_key=True),
    sa.Column("subject_id", sa.Uuid(), nullable=False),
    sa.Column("kind", sa.String(24), nullable=False),
    sa.Column("version", sa.String(32), nullable=False),
    sa.Column("channel", sa.String(24), nullable=False),
    sa.Column("form", sa.String(50)),
    sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("withdrawn_at", sa.DateTime(timezone=True)),
)
_active = LEGAL_EVIDENCE.c.withdrawn_at.is_(None)
sa.Index(
    "uq_legal_evidence_active",
    LEGAL_EVIDENCE.c.subject_id,
    LEGAL_EVIDENCE.c.kind,
    LEGAL_EVIDENCE.c.version,
    unique=True,
    postgresql_where=_active,
    sqlite_where=_active,
)
sa.Index(
    "ix_legal_evidence_subject_history",
    LEGAL_EVIDENCE.c.subject_id,
    LEGAL_EVIDENCE.c.recorded_at,
)


def _selection(subject_id: UUID, kind: str, version: str):
    table = LEGAL_EVIDENCE
    return (
        table.c.subject_id == subject_id,
        table.c.kind == kind,
        table.c.version == version,
        _active,
    )


class LegalEvidence:
    def __init__(self, transactions):
        self.transactions = transactions

    async def has(self, subject_id: UUID, kind: str, version: str) -> bool:
        async with self.transactions.transaction() as session:
            return bool(
                await session.scalar(
                    sa.select(
                        sa.exists().where(
                            *_selection(subject_id, kind, version)
                        )
                    )
                )
            )

    async def legacy_confirmed(self, user_id: UUID) -> bool:
        from ugc_bot.infrastructure.db.models import (
            AdvertiserProfileModel,
            BloggerProfileModel,
        )

        checks = (
            sa.exists().where(
                profile.user_id == user_id,
                profile.agreement_confirmed_at.is_not(None),
            )
            for profile in (AdvertiserProfileModel, BloggerProfileModel)
        )
        table = LEGAL_EVIDENCE
        entered_new_flow = sa.exists().where(
            table.c.subject_id == user_id, table.c.kind == "registration"
        )
        async with self.transactions.transaction() as session:
            return bool(
                await session.scalar(
                    sa.select(~entered_new_flow & sa.or_(*checks))
                )
            )

    async def has_registration_record(self, subject_id: UUID) -> bool:
        table = LEGAL_EVIDENCE
        async with self.transactions.transaction() as session:
            return bool(
                await session.scalar(
                    sa.select(
                        sa.exists().where(
                            table.c.subject_id == subject_id,
                            table.c.kind == "registration",
                        )
                    )
                )
            )

    async def record(
        self,
        subject_id: UUID,
        kind: str,
        version: str,
        channel: str,
        form: str | None = None,
    ) -> None:
        table = LEGAL_EVIDENCE
        async with self.transactions.transaction() as session:
            dialect = session.get_bind().dialect.name
            factory = sqlite_insert if dialect == "sqlite" else pg_insert
            await session.execute(
                factory(table)
                .values(
                    id=uuid4(),
                    subject_id=subject_id,
                    kind=kind,
                    version=version,
                    channel=channel,
                    form=form,
                    recorded_at=datetime.now(timezone.utc),
                )
                .on_conflict_do_nothing(
                    index_elements=[
                        table.c.subject_id,
                        table.c.kind,
                        table.c.version,
                    ],
                    index_where=_active,
                )
            )

    async def history(self, subject_id: UUID, *, website: bool = False):
        kind = LEGAL_EVIDENCE.c.kind
        async with self.transactions.transaction() as session:
            connection = await session.connection()
            exists = await connection.run_sync(
                lambda sync_connection: sa.inspect(sync_connection).has_table(
                    LEGAL_EVIDENCE.name
                )
            )
            if not exists:
                return []
            result = await session.execute(
                sa.select(LEGAL_EVIDENCE)
                .where(
                    LEGAL_EVIDENCE.c.subject_id == subject_id,
                    (kind == "website_lead")
                    if website
                    else (kind != "website_lead"),
                )
                .order_by(LEGAL_EVIDENCE.c.recorded_at.desc())
            )
            return result.mappings().all()

    async def withdraw_registration(self, subject_id: UUID) -> None:
        async with self.transactions.transaction() as session:
            await session.execute(
                LEGAL_EVIDENCE.update()
                .where(
                    LEGAL_EVIDENCE.c.subject_id == subject_id,
                    LEGAL_EVIDENCE.c.kind == "registration",
                    _active,
                )
                .values(withdrawn_at=datetime.now(timezone.utc))
            )
