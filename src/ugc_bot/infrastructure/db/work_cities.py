"""Extra cities are opt-in. The home point stays on the profile."""

from datetime import datetime, timezone

import sqlalchemy as sa
from geoalchemy2.functions import ST_Intersects

from ugc_bot.application.errors import OrderGeographyUnavailableError
from ugc_bot.application.geography import (
    normalize_geo_token,
    required_dispatch_city,
)
from ugc_bot.domain.order_targeting import OrderTargeting
from ugc_bot.infrastructure.db.base import Base
from ugc_bot.infrastructure.db.models import BloggerProfileModel as Profile
from ugc_bot.infrastructure.db.order_intake_models import (
    INTAKE_RECEIPTS,
    ORDER_DISPATCH_CITY_OVERRIDES,
    ORDER_DISPATCH_GEOGRAPHY_EDITS,
)

CITIES = sa.Table(
    "creator_work_cities",
    Base.metadata,
    sa.Column(
        "user_id",
        sa.Uuid,
        sa.ForeignKey("blogger_profiles.user_id", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column("city", sa.String(150), primary_key=True),
    sa.Column("region", sa.String(150), primary_key=True),
    sa.Column("country", sa.String(100), primary_key=True),
    sa.Column("lat", sa.Float, nullable=False),
    sa.Column("lon", sa.Float, nullable=False),
    sa.CheckConstraint("lat BETWEEN -90 AND 90 AND lon BETWEEN -180 AND 180"),
)


def dispatch_filters(order_id, *, for_update=False):
    """Only exact city and platforms live outside the current order."""
    receipt = INTAKE_RECEIPTS
    legacy = ORDER_DISPATCH_CITY_OVERRIDES
    edits = ORDER_DISPATCH_GEOGRAPHY_EDITS
    targeting = receipt.c.result["targeting"]
    statement = (
        sa.select(
            targeting["city"],
            targeting["platforms"],
            legacy.c.city,
            edits.c.order_id,
        )
        .select_from(receipt)
        .outerjoin(legacy, legacy.c.order_id == receipt.c.order_id)
        .outerjoin(edits, edits.c.order_id == receipt.c.order_id)
        .where(receipt.c.order_id == order_id)
    )
    return statement.with_for_update(of=receipt) if for_update else statement


def saved_filters(row, required_city=None):
    city, platforms, legacy_city, edited = (
        row if row is not None else (None, (), None, None)
    )
    # A saved geography edit supersedes both historical sources permanently.
    if edited is not None:
        city = None
    elif legacy_city is not None:
        city = legacy_city
    criteria = OrderTargeting(city=city, platforms=tuple(platforms or ()))
    if required_city is not None and (
        criteria.city is None
        or normalize_geo_token(criteria.city)
        != normalize_geo_token(required_city)
    ):
        raise OrderGeographyUnavailableError(
            "Order geography filter is unavailable."
        )
    return criteria


def _normalized_city(column):
    collapsed = sa.func.regexp_replace(column, r"\s+", " ", "g")
    return sa.func.replace(sa.func.lower(sa.func.trim(collapsed)), "ё", "е")


def matches_city(city):
    name = normalize_geo_token(city)
    return sa.or_(
        _normalized_city(Profile.city) == name,
        sa.exists().where(
            CITIES.c.user_id == Profile.user_id,
            _normalized_city(CITIES.c.city) == name,
        ),
    )


def matches_area(area):
    point = sa.func.ST_SetSRID(
        sa.func.ST_MakePoint(CITIES.c.lon, CITIES.c.lat), 4326
    )
    return sa.or_(
        ST_Intersects(Profile.location_geometry, area),
        sa.exists().where(
            CITIES.c.user_id == Profile.user_id, ST_Intersects(point, area)
        ),
    )


def current_order(order):
    at = order.created_at
    return at.replace(tzinfo=at.tzinfo or timezone.utc) >= datetime(
        2026, 11, 30, 21, tzinfo=timezone.utc
    )


def check_location(db, order, creator_id):
    """Same location predicates for a manual selection as for a dispatch."""
    area = order.location_geometry
    required_city = required_dispatch_city(
        order.geography, has_area=area is not None
    )
    row = (
        db.execute(dispatch_filters(order.order_id)).one_or_none()
        if order.financial_version
        else None
    )
    try:
        city = saved_filters(row, required_city).city
    except (OrderGeographyUnavailableError, ValueError) as exc:
        raise ValueError("creator_outside_geography") from exc
    if not city and area is None:
        return
    statement = sa.select(Profile.user_id).where(Profile.user_id == creator_id)
    if city:
        statement = statement.where(matches_city(city))
    if area is not None:
        statement = statement.where(matches_area(area))
    if not db.scalar(statement):
        raise ValueError("creator_outside_geography")
