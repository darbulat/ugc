"""A real migrated schema, synthetic facts only."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import sqlalchemy as sa
from prometheus_client import generate_latest

from ugc_bot.domain.enums import (
    AudienceGender,
    MessengerType,
    OrderStatus,
    PaymentStatus,
    UserStatus,
)
from ugc_bot.infrastructure.db.legal_evidence import LEGAL_EVIDENCE
from ugc_bot.infrastructure.db.manager_application_models import APPLICATIONS
from ugc_bot.infrastructure.db.messenger_attribution import (
    REGISTRATION_CHANNELS,
)
from ugc_bot.infrastructure.db.models import (
    AdvertiserProfileModel,
    BloggerProfileModel,
    InstagramVerificationCodeModel,
    OrderModel,
    PaymentModel,
    UserModel,
)
from ugc_bot.metrics.funnel import funnel_query, queue_query, window_end
from ugc_bot.metrics.funnel_exporter import snapshot


def test_distinct_steps_on_committed_data(financial_pg_engine):
    end = window_end(datetime.now(timezone.utc))
    at = end - timedelta(hours=2)
    old = at - timedelta(days=3)
    creator, customer, manager, abandoned = [uuid4() for _ in range(4)]
    order, unpaid, free = [uuid4() for _ in range(3)]
    with financial_pg_engine.begin() as db:
        for uid, channel, entered in (
            (creator, MessengerType.TELEGRAM, at),
            (customer, MessengerType.MAX, old),
            (manager, MessengerType.TELEGRAM, at),
            (abandoned, MessengerType.MAX, at),
        ):
            db.execute(
                sa.insert(UserModel).values(
                    user_id=uid,
                    messenger_type=channel,
                    username="synthetic",
                    status=UserStatus.ACTIVE,
                    created_at=entered,
                )
            )
        db.execute(
            sa.insert(LEGAL_EVIDENCE).values(
                id=uuid4(),
                subject_id=creator,
                kind="registration",
                version="synthetic",
                channel="miniapp",
                recorded_at=at,
            )
        )
        db.execute(
            sa.text("SET LOCAL ugc.identity_source = 'instagram_webhook'")
        )
        db.execute(sa.text("SET LOCAL ugc.identity_key = 'test-proof'"))
        db.execute(
            sa.text("SELECT set_config('ugc.identity_fact_at',:at,true)"),
            {"at": at.isoformat()},
        )
        db.execute(
            sa.insert(BloggerProfileModel).values(
                user_id=creator,
                instagram_user_id="123",
                instagram_url="https://example.test",
                topics={},
                audience_gender=AudienceGender.ALL,
                audience_age_min=18,
                audience_age_max=65,
                audience_geo="synthetic",
                price=100,
                created_at=at,
                agreement_confirmed_at=at,
                confirmed=True,
            )
        )
        for used in (False, True):
            db.execute(
                sa.insert(InstagramVerificationCodeModel).values(
                    user_id=creator,
                    code="TEST",
                    created_at=at,
                    expires_at=at + timedelta(minutes=30),
                    used=used,
                    request_channel="telegram",
                )
            )
        db.execute(
            sa.insert(REGISTRATION_CHANNELS).values(
                user_id=creator, channel="telegram", completed_at=at
            )
        )
        db.execute(
            sa.insert(AdvertiserProfileModel).values(
                user_id=customer,
                contact="synthetic",
                created_at=old,
                agreement_confirmed_at=at,
            )
        )
        db.execute(
            sa.insert(APPLICATIONS).values(
                user_id=manager, state="draft", answers={}, updated_at=at
            )
        )
        for oid in (order, unpaid, free):
            db.execute(
                sa.insert(OrderModel).values(
                    order_id=oid,
                    advertiser_id=customer,
                    product_link="https://example.test",
                    offer_text="Synthetic",
                    price=100,
                    bloggers_needed=1,
                    created_at=old if oid == order else at,
                    status=OrderStatus.CLOSED,
                    complimentary=oid == free,
                )
            )
            db.execute(
                sa.insert(PaymentModel).values(
                    order_id=oid,
                    provider="synthetic",
                    external_id=str(oid),
                    status=PaymentStatus.PENDING
                    if oid == unpaid
                    else PaymentStatus.PAID,
                    amount=100,
                    currency="RUB",
                    paid_at=None if oid == unpaid else at,
                )
            )
    with financial_pg_engine.begin() as db:
        db.execute(sa.text("SET TRANSACTION READ ONLY"))
        rows = {
            (r.role, r.step): r
            for r in db.execute(funnel_query(end))
            if r.period == "current" and r.role != "account"
        }
        assert not db.execute(queue_query(end)).all()
        assert rows["creator", "code"].unique_count == 1
        assert rows["creator", "code"].events == 2
        assert rows["creator", "expired"].unique_count == 1
        assert rows["creator", "complete"].cohort == 1
        assert rows["creator", "verified"].unique_count == 1
        assert rows["manager", "draft"].cohort == 1
        assert ("manager", "submitted") not in rows
        assert rows["customer", "complete"].cohort == 0
        assert rows["customer", "complete"].channel == "max"
        assert rows["order", "paid"].unique_count == 1
        assert rows["order", "paid"].cohort == 0
        assert rows["order", "created"].unique_count == 2
        assert rows["order", "billable"].unique_count == 1

    report = snapshot(financial_pg_engine, datetime.now(timezone.utc))
    data = generate_latest(report)
    for uid in (creator, customer, manager, abandoned, order):
        assert str(uid).encode() not in data
    assert b"synthetic" not in data
    labels = {"period": "current", "channel": "max", "role": "account"}
    assert (
        report.get_sample_value("ugc_funnel_unique", labels | {"step": "entry"})
        == 1
    )
    assert (
        report.get_sample_value(
            "ugc_funnel_unique", labels | {"step": "consent"}
        )
        == 0
    )
    assert (
        report.get_sample_value(
            "ugc_funnel_attributed_events",
            {"period": "current", "source": "telegram", "step": "code"},
        )
        == 2
    )
    with financial_pg_engine.begin() as db:
        db.execute(
            sa.update(APPLICATIONS)
            .where(APPLICATIONS.c.user_id == manager)
            .values(updated_at=at + timedelta(minutes=30))
        )
    second = snapshot(financial_pg_engine, datetime.now(timezone.utc))
    assert (
        second.get_sample_value(
            "ugc_funnel_unique",
            {
                "period": "current",
                "channel": "telegram",
                "role": "manager",
                "step": "draft",
            },
        )
        == 1
    )

    # A manual prepayment in the same window is valid per admin rules.
    with financial_pg_engine.begin() as db:
        db.execute(
            sa.update(PaymentModel)
            .where(PaymentModel.order_id == unpaid)
            .values(
                provider="manual",
                status=PaymentStatus.PAID,
                paid_at=at - timedelta(minutes=1),
            )
        )
    snapshot_after_payment = snapshot(
        financial_pg_engine, datetime.now(timezone.utc)
    )
    sale = {
        "period": "current",
        "channel": "max",
        "role": "order",
        "step": "paid",
    }
    assert (
        snapshot_after_payment.get_sample_value("ugc_funnel_unique", sale) == 2
    )
    assert (
        snapshot_after_payment.get_sample_value("ugc_funnel_cohort", sale) == 1
    )
