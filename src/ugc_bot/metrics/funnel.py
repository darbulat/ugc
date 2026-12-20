"""Read-only, bounded registration and sales snapshots. No request-time SQL."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import sqlalchemy as sa

from ugc_bot.admin.business_metrics import paid_orders
from ugc_bot.admin.order_worklist import business_order_conditions
from ugc_bot.domain.enums import PaymentStatus
from ugc_bot.infrastructure.db.browser_checkout_models import BROWSER_ATTEMPTS
from ugc_bot.infrastructure.db.checkout_models import (
    ATTEMPTS,
    INBOX,
    INBOX_STATE,
    RESULTS,
)
from ugc_bot.infrastructure.db.identity_history_models import (
    IDENTITY_OBSERVATIONS,
)
from ugc_bot.infrastructure.db.legal_evidence import LEGAL_EVIDENCE
from ugc_bot.infrastructure.db.manager_application_models import APPLICATIONS
from ugc_bot.infrastructure.db.messenger_attribution import (
    REGISTRATION_CHANNELS,
)
from ugc_bot.infrastructure.db.models import (
    AdvertiserProfileModel as Customer,
)
from ugc_bot.infrastructure.db.models import (
    BloggerProfileModel as Creator,
)
from ugc_bot.infrastructure.db.models import (
    InstagramVerificationCodeModel as Code,
)
from ugc_bot.infrastructure.db.models import (
    OrderModel as Order,
)
from ugc_bot.infrastructure.db.models import (
    PaymentModel as Payment,
)
from ugc_bot.infrastructure.db.models import (
    UserModel as User,
)

DAY = timedelta(days=1)
LAG = timedelta(minutes=5)
CHANNELS = ("telegram", "max", "unknown")
STEPS = {
    "account": ("entry", "consent", "role"),
    "creator": (
        "profile",
        "agreement",
        "code",
        "expired",
        "verified",
        "complete",
    ),
    "customer": ("profile", "complete"),
    "manager": (
        "draft",
        "submitted",
        "verified",
        "approved",
        "declined",
        "clarify",
    ),
    "order": (
        "created",
        "billable",
        "paid",
        "failed",
        "invoice_ready",
        "invoice_failed",
        "invoice_unknown",
        "browser_started",
        "browser_failed",
        "browser_review",
        "browser_canceled",
    ),
}


def _event(role, step, subject, at, *, channel=None):
    return sa.select(
        sa.literal(role).label("role"),
        sa.literal(step).label("step"),
        subject.label("subject"),
        at.label("at"),
        sa.cast(channel, sa.String).label("source"),
    )


def _registration_events():
    legal = LEGAL_EVIDENCE.c
    manager = APPLICATIONS.c
    first = IDENTITY_OBSERVATIONS.c
    registration = REGISTRATION_CHANNELS.c
    yield _event("account", "entry", User.user_id, User.created_at)
    yield _event("account", "role", User.user_id, User.role_chosen_at)
    yield _event(
        "account",
        "consent",
        legal.subject_id,
        legal.recorded_at,
        channel=legal.channel,
    ).where(legal.kind == "registration")
    yield _event("creator", "profile", Creator.user_id, Creator.created_at)
    yield _event(
        "creator", "agreement", Creator.user_id, Creator.agreement_confirmed_at
    )
    yield _event(
        "creator",
        "code",
        Code.user_id,
        Code.created_at,
        channel=Code.request_channel,
    )
    yield _event(
        "creator",
        "expired",
        Code.user_id,
        Code.expires_at,
        channel=Code.request_channel,
    ).where(~Code.used)
    # First actual proof, never a backfill or a stats refresh.
    verified = (
        sa.select(first.creator_user_id.label("uid"), first.fact_at.label("at"))
        .where(first.active)
        .distinct(first.creator_user_id)
        .order_by(first.creator_user_id, first.observation_sequence)
        .cte("first_verification")
    )
    yield _event(
        "creator",
        "verified",
        verified.c.uid,
        verified.c.at,
        channel=registration.channel,
    ).outerjoin(REGISTRATION_CHANNELS, registration.user_id == verified.c.uid)
    # A confirmation may precede the agreement. Never infer a completion
    # from a profile update or from the time an unused code was issued.
    completed = sa.func.coalesce(
        registration.completed_at,
        sa.case(
            (
                Creator.confirmed
                & Creator.agreement_confirmed_at.is_not(None)
                & verified.c.at.is_not(None),
                sa.func.greatest(Creator.agreement_confirmed_at, verified.c.at),
            )
        ),
    )
    yield (
        _event(
            "creator",
            "complete",
            Creator.user_id,
            completed,
            channel=registration.channel,
        )
        .select_from(Creator)
        .outerjoin(
            REGISTRATION_CHANNELS, registration.user_id == Creator.user_id
        )
        .outerjoin(verified, verified.c.uid == Creator.user_id)
    )
    yield _event("customer", "profile", Customer.user_id, Customer.created_at)
    yield _event(
        "customer",
        "complete",
        Customer.user_id,
        Customer.agreement_confirmed_at,
    )
    for step, at in (
        ("submitted", manager.submitted_at),
        ("verified", manager.instagram_verified_at),
    ):
        yield _event("manager", step, manager.user_id, at)
    for state in ("draft", "approved", "declined", "clarify"):
        at = manager.updated_at if state == "draft" else manager.reviewed_at
        yield _event("manager", state, manager.user_id, at).where(
            manager.state == state
        )


def _order_events():
    paid = paid_orders().c
    yield _event("order", "created", Order.order_id, Order.created_at)
    yield _event("order", "billable", Order.order_id, Order.created_at).where(
        ~Order.complimentary
    )
    yield _event(
        "order", "paid", paid.order_id, paid.paid_at, channel=paid.provider
    )
    yield _event("order", "failed", Payment.order_id, Payment.updated_at).where(
        Payment.status == PaymentStatus.FAILED
    )
    browser = BROWSER_ATTEMPTS.c
    yield _event(
        "order", "browser_started", browser.order_id, browser.created_at
    ).where(~browser.test_mode)
    for state in ("failed", "review", "canceled"):
        yield _event(
            "order", "browser_" + state, browser.order_id, browser.created_at
        ).where(~browser.test_mode, browser.state == state)
    for outcome in ("ready", "failed", "unknown"):
        yield (
            _event(
                "order",
                "invoice_" + outcome,
                ATTEMPTS.c.order_id,
                RESULTS.c.observed_at,
            )
            .select_from(ATTEMPTS.join(RESULTS))
            .where(RESULTS.c.outcome == outcome)
        )


def _events():
    people = sa.union_all(*_registration_events()).subquery()
    orders = sa.union_all(*_order_events()).subquery()
    messenger = sa.cast(User.messenger_type, sa.String)
    return sa.union_all(
        sa.select(
            people,
            User.created_at.label("entered"),
            messenger.label("origin"),
            sa.true().label("eligible"),
        ).join(User, User.user_id == people.c.subject),
        sa.select(
            orders,
            Order.created_at.label("entered"),
            messenger.label("origin"),
            (~Order.complimentary).label("eligible"),
        )
        .join(Order, Order.order_id == orders.c.subject)
        .join(User, User.user_id == Order.advertiser_id)
        .where(*business_order_conditions()),
    ).subquery()


def window_end(now: datetime) -> datetime:
    if now.tzinfo is None:
        raise ValueError("timezone required")
    return (now.astimezone(ZoneInfo("Europe/Moscow")) - LAG).replace(
        second=0, microsecond=0
    )


def funnel_query(end: datetime):
    """Count once per subject/step/window. Orders use order IDs, not buyers."""
    events = _events().c
    current = end - DAY
    start = end - 2 * DAY
    period = sa.case((events.at >= current, "current"), else_="previous")
    cohort_start = sa.case((events.at >= current, current), else_=start)
    origin = sa.case(
        (events.origin.in_(CHANNELS), events.origin), else_="unknown"
    )
    # Manual receipts may be dated before the order (date without time).
    # Count them only if both facts belong to the same reporting window.
    cohort_end = sa.case((events.at >= current, end), else_=current)
    manual = (events.step == "paid") & (events.source == "manual")
    cohort = (
        (events.entered >= cohort_start)
        & (events.entered < cohort_end)
        & ((events.entered <= events.at) | manual)
        & ((events.step != "paid") | events.eligible)
    )
    return (
        sa.select(
            period.label("period"),
            origin.label("channel"),
            events.role,
            events.step,
            sa.func.count(sa.distinct(events.subject)).label("unique_count"),
            sa.func.count(sa.distinct(events.subject))
            .filter(cohort)
            .label("cohort"),
            sa.func.count().label("events"),
            sa.func.count(sa.distinct(events.subject))
            .filter(events.at >= end - timedelta(minutes=15))
            .label("recent"),
            sa.func.max(events.at).label("latest"),
            *(
                sa.func.count().filter(events.source == channel).label(channel)
                for channel in ("telegram", "max", "miniapp")
            ),
        )
        .where(events.at >= start, events.at < end)
        .group_by(period, origin, events.role, events.step)
    )


def queue_query(now: datetime):
    """Receipt age, including items queued before the reporting interval."""
    return (
        sa.select(
            INBOX_STATE.c.state,
            sa.func.count().label("size"),
            sa.func.min(INBOX.c.received_at).label("oldest"),
        )
        .select_from(INBOX.join(INBOX_STATE))
        .where(
            INBOX_STATE.c.state.in_(("pending", "processing", "unresolved")),
            INBOX.c.received_at <= now,
        )
        .group_by(INBOX_STATE.c.state)
    )
