"""SQLAlchemy ORM models for persistence."""

from datetime import date, datetime, timezone
from decimal import Decimal
from enum import StrEnum
from typing import Optional
from uuid import UUID, uuid4

import sqlalchemy as sa
from geoalchemy2 import Geometry
from geoalchemy2.elements import WKTElement
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from ugc_bot.domain.enums import (
    AudienceGender,
    AuditAction,
    BloggerGender,
    ComplaintStatus,
    InteractionStatus,
    MessengerType,
    OrderStatus,
    OrderType,
    OutboxEventStatus,
    PaymentStatus,
    PayoutRequestStatus,
    RaterRole,
    UserStatus,
    WorkFormat,
)
from ugc_bot.domain.feedback import MAX_SERVICE_RATING, MIN_SERVICE_RATING
from ugc_bot.infrastructure.db import (
    browser_checkout_models as _browser_checkout_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (
    checkout_models as _checkout_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (
    instagram_maintenance_models as _instagram_maintenance_models,  # noqa: F401
)
from ugc_bot.infrastructure.db.base import Base
from ugc_bot.infrastructure.db.financial_schema import TRIGGER_SQL
from ugc_bot.infrastructure.db.journal_order_schema import add_journal_order
from ugc_bot.infrastructure.db.legacy_opening_schema import (
    extend_opening_metadata,
)
from ugc_bot.infrastructure.db.legal_evidence import (
    LEGAL_EVIDENCE,  # noqa: F401
)
from ugc_bot.infrastructure.db.manual_grant_schema import (
    extend_manual_grant_metadata,
)
from ugc_bot.infrastructure.db.social_models import (
    SocialAccountModel,  # noqa: F401
)


class _GeometryOrText(TypeDecorator):
    """PostgreSQL: Geometry; SQLite: Text (WKT) so tests run without PostGIS."""

    impl = Text
    cache_ok = True
    spatial_index = True
    use_N_D_index = False

    def load_dialect_impl(self, dialect):
        if dialect is None or dialect.name == "postgresql":
            return Geometry(geometry_type=self.geometry_type, srid=self.srid)
        return Text()

    def __init__(self, geometry_type: str, srid: int = 4326, **kwargs):
        self.geometry_type = geometry_type
        self.srid = srid
        super().__init__(**kwargs)

    def process_bind_param(self, value, dialect):
        """SQLite: WKT string; PostgreSQL: WKT string or WKTElement."""
        if value is None:
            return None
        if dialect.name != "postgresql":
            if hasattr(value, "desc"):
                return value.desc
            return value
        if isinstance(value, str):
            return WKTElement(value, srid=self.srid)
        return value

    def process_result_value(self, value, dialect):
        """Return value as-is (string from SQLite, WKB from PostgreSQL)."""
        return value


class _JsonbOrJson(TypeDecorator):
    """PostgreSQL: JSONB; SQLite: JSON so tests run without PostgreSQL."""

    impl = JSON
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            return JSONB()
        return JSON()


_ENUM_NAME_MAP: dict[type[StrEnum], str] = {
    MessengerType: "messenger_type",
    UserStatus: "user_status",
    AudienceGender: "audience_gender",
    BloggerGender: "blogger_gender",
    OrderStatus: "order_status",
    OrderType: "order_type",
    InteractionStatus: "interaction_status",
    ComplaintStatus: "complaint_status",
    OutboxEventStatus: "outbox_event_status",
    PaymentStatus: "payment_status",
    PayoutRequestStatus: "payout_request_status",
    RaterRole: "rater_role",
    WorkFormat: "work_format",
    AuditAction: "audit_action",
}


def _enum_column(enum_class: type[StrEnum]) -> Enum:
    """Create a SQLAlchemy Enum using enum values."""

    return Enum(
        enum_class,
        name=_ENUM_NAME_MAP[enum_class],
        values_callable=lambda enums: [e.value for e in enums],
        validate_strings=True,
        native_enum=True,
    )


class UserModel(Base):
    """User ORM model."""

    __tablename__ = "users"

    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("uuid_generate_v4()"),
    )
    telegram_id: Mapped[Optional[str]] = mapped_column(
        String, nullable=True, unique=True, index=True
    )
    max_id: Mapped[Optional[str]] = mapped_column(
        String, nullable=True, unique=True, index=True
    )
    max_chat_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    messenger_type: Mapped[MessengerType] = mapped_column(
        _enum_column(MessengerType),
        nullable=False,
    )
    username: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[UserStatus] = mapped_column(
        _enum_column(UserStatus), nullable=False
    )
    issue_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
        index=True,
    )
    role_chosen_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_role_reminder_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    telegram: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    admin: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    referral_code: Mapped[Optional[str]] = mapped_column(
        String(32), nullable=True, unique=True
    )
    referral_payout_rate: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(5, 4), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )
    country: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    language: Mapped[Optional[str]] = mapped_column(
        String(10), nullable=True, default=None
    )
    registration_source: Mapped[Optional[str]] = mapped_column(
        String(48), nullable=True
    )


class BloggerProfileModel(Base):
    """Blogger profile ORM model."""

    __tablename__ = "blogger_profiles"
    __table_args__ = (
        sa.Index(
            "uq_blogger_verified_instagram_identity",
            sa.func.trim(sa.column("instagram_user_id")),
            unique=True,
            postgresql_where=sa.text(
                "confirmed AND trim(instagram_user_id) <> ''"
            ),
            sqlite_where=sa.text("confirmed AND trim(instagram_user_id) <> ''"),
        ),
        sa.Index(
            "ix_blogger_profiles_confirmed",
            "confirmed",
            postgresql_where=sa.text("confirmed = true"),
        ),
    )

    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    instagram_url: Mapped[str] = mapped_column(
        String, nullable=False, unique=True
    )
    confirmed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    city: Mapped[str] = mapped_column(
        String, nullable=False, server_default=text("''")
    )
    topics: Mapped[dict] = mapped_column(JSONB, nullable=False)
    audience_gender: Mapped[AudienceGender] = mapped_column(
        _enum_column(AudienceGender), nullable=False
    )
    audience_age_min: Mapped[int] = mapped_column(Integer, nullable=False)
    audience_age_max: Mapped[int] = mapped_column(Integer, nullable=False)
    audience_geo: Mapped[str] = mapped_column(String, nullable=False)
    price: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False)
    barter: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    work_format: Mapped[WorkFormat] = mapped_column(
        _enum_column(WorkFormat),
        nullable=False,
        server_default=text("'ugc_only'"),
    )
    wanted_to_change_terms_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    blogger_gender: Mapped[Optional[BloggerGender]] = mapped_column(
        _enum_column(BloggerGender), nullable=True
    )
    instagram_user_id: Mapped[Optional[str]] = mapped_column(
        String, nullable=True
    )
    instagram_followers_count: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )
    instagram_username: Mapped[Optional[str]] = mapped_column(
        String, nullable=True
    )
    instagram_stats_fetched_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    birth_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    region: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    location_geometry: Mapped[Optional[object]] = mapped_column(
        _GeometryOrText(geometry_type="MULTIPOINT", srid=4326),
        nullable=True,
    )
    country: Mapped[str] = mapped_column(
        String, nullable=False, server_default=text("'russia'")
    )
    currency: Mapped[str] = mapped_column(
        String(3), nullable=False, server_default=text("'RUB'")
    )
    agreement_confirmed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    phone: Mapped[Optional[str]] = mapped_column(String, nullable=True)


class InstagramStatsModel(Base):
    """Instagram stats ORM model (Rapid API response per user)."""

    __tablename__ = "instagram_stats"

    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    raw_response: Mapped[dict] = mapped_column(JSONB, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    followers_count: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )
    follows_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    media_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    instagram_username: Mapped[Optional[str]] = mapped_column(
        String, nullable=True
    )
    biography: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    provider: Mapped[str] = mapped_column(
        String(64), nullable=False, server_default=text("'rapid_api'")
    )
    instagram_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True
    )
    # Profile fields
    full_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    is_professional_account: Mapped[Optional[bool]] = mapped_column(
        nullable=True
    )
    is_business_account: Mapped[Optional[bool]] = mapped_column(nullable=True)
    category_name: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    external_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Engagement metrics (computed from recent posts)
    avg_likes: Mapped[Optional[float]] = mapped_column(nullable=True)
    avg_comments: Mapped[Optional[float]] = mapped_column(nullable=True)
    avg_video_views: Mapped[Optional[float]] = mapped_column(nullable=True)
    engagement_rate: Mapped[Optional[float]] = mapped_column(nullable=True)
    posting_frequency_days: Mapped[Optional[float]] = mapped_column(
        nullable=True
    )
    # Content structure
    total_video_count: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )
    total_photo_count: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )
    video_ratio: Mapped[Optional[float]] = mapped_column(nullable=True)
    # Audience quality signals
    followers_to_follows_ratio: Mapped[Optional[float]] = mapped_column(
        nullable=True
    )
    comments_to_likes_ratio: Mapped[Optional[float]] = mapped_column(
        nullable=True
    )


class AdvertiserProfileModel(Base):
    """Advertiser profile ORM model."""

    __tablename__ = "advertiser_profiles"

    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    contact: Mapped[str] = mapped_column(
        String, nullable=False
    )  # phone for contact
    brand: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    site_link: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    city: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    company_activity: Mapped[Optional[str]] = mapped_column(
        String, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )
    agreement_confirmed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class OrderModel(Base):
    """Order ORM model."""

    __tablename__ = "orders"

    legacy_referrals_archived: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )

    work_results_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )

    offer_reserve_until: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # NULL is a pre-existing order. An empty object is a new, unapproved card.
    creator_offer_card: Mapped[Optional[dict[str, str]]] = mapped_column(
        JSON(none_as_null=True).with_variant(
            JSONB(none_as_null=True), "postgresql"
        ),
        nullable=True,
    )

    complimentary: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    dispatch_stopped: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    financial_version: Mapped[Optional[str]] = mapped_column(
        String, nullable=True
    )

    order_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("uuid_generate_v4()"),
    )
    advertiser_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    order_type: Mapped[OrderType] = mapped_column(
        _enum_column(OrderType),
        nullable=False,
        server_default=text("'ugc_only'"),
    )
    product_link: Mapped[str] = mapped_column(String, nullable=False)
    offer_text: Mapped[str] = mapped_column(Text, nullable=False)
    barter_description: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True
    )
    price: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False)
    bloggers_needed: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[OrderStatus] = mapped_column(
        _enum_column(OrderStatus), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
        index=True,
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )
    content_usage: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    deadlines: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    geography: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    product_photo_file_id: Mapped[Optional[str]] = mapped_column(
        String, nullable=True
    )
    min_followers: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    max_followers: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    min_age: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    max_age: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    min_publications: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )
    max_publications: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )
    min_rating: Mapped[Optional[float]] = mapped_column(
        Numeric(3, 2), nullable=True
    )
    required_blogger_gender: Mapped[Optional[BloggerGender]] = mapped_column(
        _enum_column(BloggerGender), nullable=True
    )
    filter_by_price: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    price_filter_delta: Mapped[Optional[float]] = mapped_column(
        Numeric(10, 2), nullable=True
    )
    filter_by_placement: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    filter_by_barter: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    location_geometry: Mapped[Optional[object]] = mapped_column(
        _GeometryOrText(geometry_type="MULTIPOLYGON", srid=4326),
        nullable=True,
    )
    currency: Mapped[str] = mapped_column(
        String(3), nullable=False, server_default=text("'RUB'")
    )
    last_round_robin_index: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    brief_link: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    def __str__(self) -> str:
        text = self.offer_text or ""
        short_text = (text[:50] + "…") if len(text) > 50 else text
        created = (
            self.created_at.strftime("%Y-%m-%d") if self.created_at else ""
        )
        price = f"{self.price:,.0f}" if self.price is not None else "0"
        short_id = str(self.order_id)[:8]
        return f"[{short_id}] {short_text} ({price} {self.currency}, {created})"


class CountryModel(Base):
    """Country ORM model."""

    __tablename__ = "countries"

    code: Mapped[str] = mapped_column(String(8), primary_key=True)
    name_native: Mapped[str] = mapped_column(String, nullable=False)
    currency_code: Mapped[str] = mapped_column(String(3), nullable=False)
    currency_symbol: Mapped[str] = mapped_column(String(10), nullable=False)
    tax_rate: Mapped[Decimal] = mapped_column(
        Numeric(5, 4), nullable=False, server_default=text("0")
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )


class LanguageModel(Base):
    """Language ORM model."""

    __tablename__ = "languages"

    code: Mapped[str] = mapped_column(String(10), primary_key=True)
    name_native: Mapped[str] = mapped_column(String(64), nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )


class ContactPricingModel(Base):
    """Contact pricing ORM model."""

    __tablename__ = "contact_pricing"

    country_code: Mapped[str] = mapped_column(
        String(2), primary_key=True, server_default=text("'ru'")
    )
    bloggers_count: Mapped[int] = mapped_column(Integer, primary_key=True)
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    currency: Mapped[str] = mapped_column(
        String(3), nullable=False, server_default=text("'RUB'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class BotTextModel(Base):
    """Localized bot text ORM model (key, locale -> value)."""

    __tablename__ = "bot_texts"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    locale: Mapped[str] = mapped_column(String(16), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )


class OfferDispatchModel(Base):
    """ORM model for tracking offer dispatches and responses."""

    __tablename__ = "offer_dispatches"

    order_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("orders.order_id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    blogger_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    accepted: Mapped[Optional[bool]] = mapped_column(Boolean(), nullable=True)
    in_offer: Mapped[bool] = mapped_column(
        Boolean(), nullable=False, server_default=text("true")
    )
    manager_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="SET NULL"),
        nullable=True,
    )
    ugc_video_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    rejection_reason: Mapped[Optional[str]] = mapped_column(
        String, nullable=True, default=None
    )
    desired_price: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(10, 2), nullable=True, default=None
    )


class BloggerRatingModel(Base):
    """ORM model for blogger ratings."""

    __tablename__ = "blogger_ratings"
    __table_args__ = (
        UniqueConstraint(
            "blogger_id",
            "order_id",
            "rater_id",
            name="uq_blogger_order_rater_rating",
        ),
    )

    rating_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("uuid_generate_v4()"),
    )
    blogger_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    order_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("orders.order_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    rater_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    rater_role: Mapped[RaterRole] = mapped_column(
        _enum_column(RaterRole), nullable=False
    )
    score: Mapped[int] = mapped_column(sa.SmallInteger(), nullable=False)
    comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class ManagerOrderModel(Base):
    """Manager-to-order assignment ORM model."""

    __tablename__ = "manager_orders"

    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    order_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("orders.order_id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class InteractionModel(Base):
    """Interaction ORM model."""

    __tablename__ = "interactions"
    __table_args__ = (
        sa.Index(
            "ix_interactions_status_next_check_at",
            "status",
            "next_check_at",
        ),
    )

    interaction_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("uuid_generate_v4()"),
    )
    order_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("orders.order_id", ondelete="CASCADE"),
        nullable=False,
    )
    blogger_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
    )
    advertiser_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
    )
    status: Mapped[InteractionStatus] = mapped_column(
        _enum_column(InteractionStatus), nullable=False
    )
    from_advertiser: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    from_blogger: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    postpone_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    next_check_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )


class InstagramVerificationCodeModel(Base):
    """Instagram verification code ORM model."""

    __tablename__ = "instagram_verification_codes"

    request_channel: Mapped[str | None] = mapped_column(String(8))

    code_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("uuid_generate_v4()"),
    )
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
    )
    code: Mapped[str] = mapped_column(String(8), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    used: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    link_max_id: Mapped[Optional[str]] = mapped_column(
        String, nullable=True, default=None
    )
    link_max_chat_id: Mapped[Optional[str]] = mapped_column(
        String, nullable=True, default=None
    )
    link_username: Mapped[Optional[str]] = mapped_column(
        String, nullable=True, default=None
    )
    link_phone: Mapped[Optional[str]] = mapped_column(
        String, nullable=True, default=None
    )


class ComplaintModel(Base):
    """Complaint ORM model."""

    __tablename__ = "complaints"

    complaint_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("uuid_generate_v4()"),
    )
    reporter_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
    )
    reported_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
    )
    order_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("orders.order_id", ondelete="CASCADE"),
        nullable=False,
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    file_ids: Mapped[Optional[list[str]]] = mapped_column(JSON, nullable=True)
    status: Mapped[ComplaintStatus] = mapped_column(
        _enum_column(ComplaintStatus), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class PaymentModel(Base):
    """Payment ORM model."""

    __tablename__ = "payments"

    financial_version: Mapped[Optional[str]] = mapped_column(
        String, nullable=True
    )
    captured_minor: Mapped[Optional[int]] = mapped_column(
        BigInteger, nullable=True
    )
    __table_args__ = (
        UniqueConstraint(
            "payment_id",
            "order_id",
            "currency",
            name="uq_payment_allocation_scope",
        ),
        sa.CheckConstraint(
            "captured_minor IS NULL OR captured_minor >= 0",
            name="ck_payment_captured_nonnegative",
        ),
    )

    payment_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("uuid_generate_v4()"),
    )
    order_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("orders.order_id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    provider: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[PaymentStatus] = mapped_column(
        _enum_column(PaymentStatus), nullable=False, index=True
    )
    amount: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    external_id: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )
    paid_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )

    order: Mapped["OrderModel"] = relationship(lazy="selectin")


class NpsResponseModel(Base):
    """Service ratings and survey responses, including historical records."""

    @classmethod
    def is_service_rating(cls) -> sa.ColumnElement[bool]:
        return cls.score.between(MIN_SERVICE_RATING, MAX_SERVICE_RATING)

    __tablename__ = "nps_responses"

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("uuid_generate_v4()"),
    )
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    score: Mapped[int] = mapped_column(Integer, nullable=False)
    comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class SupportMessageModel(Base):
    """Support message mapping: Telegram group message → Max user chat."""

    __tablename__ = "support_messages"

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("uuid_generate_v4()"),
    )
    user_chat_id: Mapped[str] = mapped_column(
        String(255), nullable=False, index=True
    )
    support_chat_message_id: Mapped[int] = mapped_column(
        BigInteger, nullable=False, index=True, unique=True
    )
    user_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class OutboxEventModel(Base):
    """Outbox event ORM model for reliable event publishing."""

    __tablename__ = "outbox_events"

    event_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("uuid_generate_v4()"),
    )
    event_type: Mapped[str] = mapped_column(String, nullable=False, index=True)
    aggregate_id: Mapped[str] = mapped_column(
        String, nullable=False, index=True
    )
    aggregate_type: Mapped[str] = mapped_column(String, nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[OutboxEventStatus] = mapped_column(
        _enum_column(OutboxEventStatus),
        nullable=False,
        default=OutboxEventStatus.PENDING,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    processed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    claimed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class UserReferralBindingModel(Base):
    """Referrer-to-referred user binding ORM model."""

    __tablename__ = "user_referral_bindings"
    __table_args__ = (
        sa.CheckConstraint(
            "referrer_user_id <> referred_user_id", name="ck_binding_not_self"
        ),
        UniqueConstraint("referred_user_id", name="uq_first_referral_binding"),
    )

    referrer_user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    referred_user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class ManagerCreatorFollowupModel(Base):
    """When a manager should next contact an invited creator."""

    __tablename__ = "manager_creator_followups"

    manager_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    creator_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    remind_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class UserReferralPendingModel(Base):
    """Pending referral binding until creator registration."""

    __tablename__ = "user_referral_pending"
    __table_args__ = (
        sa.CheckConstraint(
            "referrer_user_id <> user_id", name="ck_pending_not_self"
        ),
        UniqueConstraint("user_id", name="uq_pending_first_invite"),
    )

    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    referrer_user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class LegacyFinancialCaseModel(Base):
    """One legacy source case; money is never copied or adjusted here."""

    __tablename__ = "legacy_financial_cases"
    interaction_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("interactions.interaction_id"),
        primary_key=True,
    )
    source: Mapped[str] = mapped_column(String(40), nullable=False)
    cause: Mapped[str] = mapped_column(String(80), nullable=False)
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )
    released: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class LegacyFinancialCaseEventModel(Base):
    """Append-only operational history, including every review/reopen."""

    __tablename__ = "legacy_financial_case_events"
    event_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True
    )
    interaction_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("legacy_financial_cases.interaction_id"),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    actor_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.user_id"), nullable=True
    )
    decision: Mapped[str] = mapped_column(String(40), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    command_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True), unique=True, nullable=True
    )
    details: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class LegacyFinancialGuardModel(Base):
    """Durable safety-stop, not a second balance or a mutable income row.

    More than one dispute can block a wallet. No ordinary feedback or
    status edit releases a block; release requires a separate financial review.
    User row locks coordinate issue commits and every legacy payout writer.
    """

    __tablename__ = "legacy_financial_guards"

    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.user_id"), primary_key=True
    )
    currency: Mapped[str] = mapped_column(String(3), primary_key=True)
    interaction_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("interactions.interaction_id"),
        primary_key=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class PayoutRequestModel(Base):
    """Payout request ORM model for users (referrers)."""

    __tablename__ = "payout_requests"

    payout_protocol: Mapped[Optional[str]] = mapped_column(
        String(32), nullable=True
    )

    request_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("uuid_generate_v4()"),
    )
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
    )
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    status: Mapped[PayoutRequestStatus] = mapped_column(
        _enum_column(PayoutRequestStatus),
        nullable=False,
        server_default=text("'pending'"),
    )
    amount: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(10, 2),
        nullable=True,
    )
    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        server_default=text("'RUB'"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    __table_args__ = (
        sa.Index(
            "uq_payout_request_user_currency_day",
            "user_id",
            "currency",
            sa.func.date(sa.text("requested_at AT TIME ZONE 'UTC'")),
            unique=True,
            postgresql_where=sa.text(
                "payout_protocol IS NULL AND "
                "status NOT IN ('cancelled', 'deleted')"
            ),
        ),
    )


class ReferralIncomeEntryModel(Base):
    """Denormalized referral income record per order."""

    __tablename__ = "referral_income_entries"

    entry_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("uuid_generate_v4()"),
    )
    referrer_user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id"),
        nullable=False,
        index=True,
    )
    referred_user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id"),
        nullable=False,
    )
    order_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("orders.order_id"),
        nullable=False,
    )
    income_type: Mapped[str] = mapped_column(String(20), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    platform_revenue: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), nullable=False
    )
    commission_rate: Mapped[Decimal] = mapped_column(
        Numeric(5, 4), nullable=False
    )
    commission_amount: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    __table_args__ = (
        sa.CheckConstraint(
            "referrer_user_id <> referred_user_id", name="ck_income_not_self"
        ),
        UniqueConstraint(
            "order_id",
            "referred_user_id",
            "income_type",
            name="uq_income_order_referred_type",
        ),
        UniqueConstraint(
            "order_id",
            "referrer_user_id",
            "referred_user_id",
            "income_type",
            name="uq_referral_income_order_referrer_referred_type",
        ),
    )


class AuditLogModel(Base):
    """Generic audit log for tracking entity changes."""

    __tablename__ = "audit_log"

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        server_default=text("uuid_generate_v4()"),
    )
    entity_type: Mapped[str] = mapped_column(String(50), nullable=False)
    entity_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), nullable=False
    )
    action: Mapped[AuditAction] = mapped_column(
        _enum_column(AuditAction), nullable=False
    )
    old_values: Mapped[Optional[dict]] = mapped_column(
        _JsonbOrJson(), nullable=True
    )
    new_values: Mapped[dict] = mapped_column(_JsonbOrJson(), nullable=False)
    changed_by: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="SET NULL"),
        nullable=True,
    )
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(tz=timezone.utc),
        server_default=text("now()"),
    )

    __table_args__ = (
        sa.Index(
            "ix_audit_log_entity",
            "entity_type",
            "entity_id",
            "changed_at",
        ),
    )


class FinancialPolicyVersionModel(Base):
    __tablename__ = "financial_policy_versions"

    version: Mapped[str] = mapped_column(String, primary_key=True)
    approved_by: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.user_id"), nullable=False
    )
    approved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    effective_from: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    refund_window_seconds: Mapped[int] = mapped_column(
        BigInteger, nullable=False
    )
    rules: Mapped[dict] = mapped_column(_JsonbOrJson(), nullable=False)
    __table_args__ = (
        sa.CheckConstraint(
            "refund_window_seconds > 0", name="ck_policy_refund_window_positive"
        ),
    )


class OrderItemModel(Base):
    __tablename__ = "order_items"

    paid_item_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    order_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("orders.order_id"), nullable=False
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    selection_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    accompaniment_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    policy_version: Mapped[str] = mapped_column(
        String, ForeignKey("financial_policy_versions.version"), nullable=False
    )
    selection_due_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    selection_state: Mapped[str] = mapped_column(
        String, nullable=False, server_default=text("'created'")
    )
    captured_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    quote_key: Mapped[str] = mapped_column(String, nullable=False)
    quote_payload: Mapped[dict] = mapped_column(_JsonbOrJson(), nullable=False)
    __table_args__ = (
        UniqueConstraint("order_id", "ordinal", name="uq_item_order_ordinal"),
        UniqueConstraint(
            "paid_item_id",
            "order_id",
            "currency",
            name="uq_item_allocation_scope",
        ),
        sa.CheckConstraint("ordinal > 0", name="ck_item_ordinal_positive"),
        sa.CheckConstraint(
            "selection_minor > 0 AND accompaniment_minor >= 0",
            name="ck_item_components_nonnegative",
        ),
        sa.CheckConstraint(
            "currency = 'RUB'", name="ck_item_published_currency"
        ),
    )


class ItemAssignmentModel(Base):
    __tablename__ = "item_assignments"

    assignment_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    paid_item_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("order_items.paid_item_id"),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    creator_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.user_id"), nullable=False
    )
    manager_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.user_id"), nullable=True
    )
    valid_from: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    valid_to: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    actor_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.user_id"), nullable=False
    )
    __table_args__ = (
        UniqueConstraint(
            "assignment_id", "paid_item_id", name="uq_assignment_id_item"
        ),
        UniqueConstraint(
            "paid_item_id", "version", name="uq_assignment_item_version"
        ),
        sa.CheckConstraint(
            "version > 0 AND (valid_to IS NULL OR valid_to >= valid_from)",
            name="ck_assignment_validity",
        ),
        sa.Index(
            "uq_assignment_current_item",
            "paid_item_id",
            unique=True,
            postgresql_where=text("valid_to IS NULL"),
            sqlite_where=text("valid_to IS NULL"),
        ),
    )


class PaymentItemAllocationModel(Base):
    __tablename__ = "payment_item_allocations"

    allocation_key: Mapped[str] = mapped_column(String, primary_key=True)
    payment_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), nullable=False
    )
    paid_item_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), nullable=False
    )
    order_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), nullable=False
    )
    component: Mapped[str] = mapped_column(String, nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["payment_id", "order_id", "currency"],
            ["payments.payment_id", "payments.order_id", "payments.currency"],
            name="fk_allocation_payment_scope",
        ),
        sa.ForeignKeyConstraint(
            ["paid_item_id", "order_id", "currency"],
            [
                "order_items.paid_item_id",
                "order_items.order_id",
                "order_items.currency",
            ],
            name="fk_allocation_item_scope",
        ),
        UniqueConstraint(
            "paid_item_id", "component", name="uq_item_component_allocation"
        ),
        sa.CheckConstraint("amount_minor > 0", name="ck_allocation_positive"),
        sa.CheckConstraint(
            "component IN ('selection', 'accompaniment')",
            name="ck_allocation_component",
        ),
    )


from ugc_bot.infrastructure.db.ledger_schema import ledger_tables  # noqa: E402
from ugc_bot.infrastructure.db.management_basis_schema import (  # noqa: E402
    add_management_basis_applicability,
)
from ugc_bot.infrastructure.db.management_reward_schema import (  # noqa: E402
    add_management_reward_standard,
)
from ugc_bot.infrastructure.db.snapshot_grade_schema import (  # noqa: E402
    add_client_grade_applicability,
)

_LEDGER_TABLES = ledger_tables(Base.metadata)
add_journal_order(_LEDGER_TABLES["financial_movements"])
add_client_grade_applicability(_LEDGER_TABLES["rate_snapshots"])
add_management_basis_applicability(_LEDGER_TABLES["rate_snapshots"])
add_management_reward_standard(_LEDGER_TABLES["financial_obligations"])


# Extend core tables before SQLAlchemy maps their columns.
from ugc_bot.infrastructure.db import (  # noqa: E402
    collaboration_models as _collaboration_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    financial_lifecycle_models as _financial_lifecycle_models,  # noqa: F401
)
from ugc_bot.infrastructure.db.financial_lifecycle_schema import (  # noqa: E402
    extend_ledger_metadata,
)

extend_ledger_metadata(Base.metadata)
extend_manual_grant_metadata(Base.metadata)
extend_opening_metadata(Base.metadata)


class FinancialWalletModel(Base):
    __table__ = _LEDGER_TABLES["financial_wallets"]


class RateSnapshotModel(Base):
    __table__ = _LEDGER_TABLES["rate_snapshots"]


class FinancialObligationModel(Base):
    __table__ = _LEDGER_TABLES["financial_obligations"]


class FinancialMovementModel(Base):
    __table__ = _LEDGER_TABLES["financial_movements"]


class FinancialAuditEventModel(Base):
    __table__ = _LEDGER_TABLES["financial_audit_events"]


# The same PostgreSQL guards apply to full metadata.create_all and migrations.

sa.event.listen(
    PaymentItemAllocationModel.__table__,
    "after_create",
    sa.DDL(TRIGGER_SQL).execute_if(dialect="postgresql"),
)


# Register canonical identity history with the full metadata.
from ugc_bot.infrastructure.db import (  # noqa: E402
    accompaniment_refund_models as _accompaniment_refund_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    campaign_analytics_models as _campaign_analytics_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    campaign_digest_models as _campaign_digest_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    campaign_models as _campaign_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    campaign_review_models as _campaign_review_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    campaign_runtime_models as _campaign_runtime_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    correction_approval_models as _correction_approval_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    correction_models as _correction_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    creator_transfer_models as _creator_transfer_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    customer_workflow_models as _customer_workflow_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    debt_recovery_models as _debt_recovery_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    entitlement_models as _entitlement_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    financial_review_models as _financial_review_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    identity_history_models as _identity_history_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    manual_grant_models as _manual_grant_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    messenger_linking_models as _messenger_linking_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    notice_delivery_models as _notice_delivery_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    order_funnel_models as _order_funnel_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    order_image_models as _order_image_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    order_intake_models as _order_intake_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    order_result_models as _order_result_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    override_models as _override_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    paid_selection_models as _paid_selection_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    partner_admin_models as _partner_admin_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    payout_contract_models as _payout_contract_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    payout_models as _payout_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    refund_original_models as _refund_original_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    replacement_models as _replacement_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    selection_delivery_models as _selection_delivery_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    selection_maturity_models as _selection_maturity_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    subscription_models as _subscription_models,  # noqa: F401
)
from ugc_bot.infrastructure.db import (  # noqa: E402
    work_entitlement_models as _work_entitlement_models,  # noqa: F401
)
