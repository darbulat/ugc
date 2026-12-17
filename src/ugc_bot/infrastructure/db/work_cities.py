"""Extra cities are opt-in. The home point stays on the profile."""

from datetime import datetime, timezone

import sqlalchemy as sa
from geoalchemy2.functions import ST_Intersects

from ugc_bot.application.geography import parse_geography
from ugc_bot.infrastructure.db.base import Base
from ugc_bot.infrastructure.db.models import BloggerProfileModel as Profile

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


def matches_city(city):
    name = city.strip().casefold()
    return sa.or_(
        sa.func.lower(sa.func.trim(Profile.city)) == name,
        sa.exists().where(
            CITIES.c.user_id == Profile.user_id,
            sa.func.lower(CITIES.c.city) == name,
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
    if not current_order(order):
        return
    spec = parse_geography(order.geography)
    if not spec or spec.type == "world":
        return
    if order.location_geometry is not None:
        rule = matches_area(order.location_geometry)
    else:
        rule = matches_city(order.geography)
    if not db.scalar(
        sa.select(Profile.user_id).where(Profile.user_id == creator_id, rule)
    ):
        raise ValueError("creator_outside_geography")
