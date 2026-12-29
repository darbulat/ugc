"""Instagram metrics for selection, directories and account views."""

import sqlalchemy as sa

from ugc_bot.infrastructure.db.instagram_discovery_models import DISCOVERY
from ugc_bot.infrastructure.db.instagram_maintenance_models import HEALTH
from ugc_bot.infrastructure.db.models import (
    BloggerProfileModel,
    InstagramStatsModel,
)
from ugc_bot.infrastructure.db.social_models import SocialAccountModel


def instagram_metrics(context: str):
    """One row per creator. Never use a collection attempt as an observation."""
    if not context.strip():
        raise ValueError("Instagram identity context required")
    p, s = BloggerProfileModel, InstagramStatsModel
    h, d = HEALTH.c, DISCOVERY.c
    social = SocialAccountModel
    bound = sa.or_(
        h.user_id.is_(None),
        sa.and_(
            h.meta_id == p.instagram_user_id, h.identity_context == context
        ),
    )

    def current(at):
        return sa.and_(
            bound, sa.or_(h.identity_since.is_(None), at >= h.identity_since)
        )

    # Public legacy IDs and Meta scoped IDs are different namespaces.
    # After a re-link require a successful observation for the new handle.
    legacy = sa.and_(
        current(h.metrics_observed_at),
        sa.or_(
            h.identity_since.is_(None),
            sa.func.lower(s.instagram_username)
            == sa.func.lower(p.instagram_username),
        ),
    )

    def observation(count, at, valid):
        return sa.case((sa.and_(valid, count >= 0), at))

    graph_at = observation(
        p.instagram_followers_count,
        p.instagram_stats_fetched_at,
        current(p.instagram_stats_fetched_at),
    )
    social_at = observation(
        social.followers_count,
        social.metrics_fetched_at,
        current(social.metrics_fetched_at),
    )
    discovery_at = observation(
        d.followers_count,
        d.followers_observed_at,
        current(d.followers_observed_at),
    )
    legacy_at = observation(s.followers_count, h.metrics_observed_at, legacy)
    # PostgreSQL ignores NULLs in greatest(). A failed attempt can update
    # s.fetched_at, so only the successful observation is eligible here.
    latest = sa.func.greatest(social_at, graph_at, discovery_at, legacy_at)
    historical = sa.and_(legacy, s.followers_count >= 0)
    graph = sa.and_(
        p.instagram_followers_count >= 0, current(p.instagram_stats_fetched_at)
    )

    def followers(stored, primary, discovered, fallback):
        # The verified social row carries the original source for a profile
        # snapshot. Prefer that row on ties, then Graph, then Discovery.
        return sa.case(
            (social_at == latest, stored),
            (graph_at == latest, primary),
            (discovery_at == latest, discovered),
            (historical, fallback),
            (graph, primary),
        )

    media_at = observation(
        d.media_count, d.media_observed_at, current(d.media_observed_at)
    )
    old_media_at = observation(s.media_count, h.metrics_observed_at, legacy)
    return (
        sa.select(
            p.user_id,
            p.instagram_user_id.label("meta_id"),
            followers(
                social.followers_count,
                p.instagram_followers_count,
                d.followers_count,
                s.followers_count,
            ).label("followers"),
            latest.label("observed_at"),
            followers(
                social.metrics_source,
                "instagram_graph_api",
                "meta_business_discovery",
                s.provider,
            ).label("source"),
            sa.and_(historical, s.instagram_id == p.instagram_user_id).label(
                "legacy_id_matches"
            ),
            sa.case(
                (
                    media_at == sa.func.greatest(media_at, old_media_at),
                    d.media_count,
                ),
                (sa.and_(legacy, s.media_count >= 0), s.media_count),
            ).label("media"),
            sa.case((legacy, s.full_name)).label("legacy_name"),
            # A partial refresh can retain a name from an older observation.
            sa.case(
                (
                    current(
                        sa.cast(
                            d.details["name"]["observed_at"].as_string(),
                            sa.DateTime(timezone=True),
                        )
                    ),
                    sa.func.nullif(
                        sa.func.trim(d.details["name"]["value"].as_string()), ""
                    ),
                )
            ).label("meta_name"),
        )
        .select_from(p)
        .outerjoin(HEALTH, h.user_id == p.user_id)
        .outerjoin(s, s.user_id == p.user_id)
        .outerjoin(
            social,
            sa.and_(
                social.user_id == p.user_id,
                social.platform == "instagram",
                social.verified.is_(True),
                p.confirmed.is_(True),
                social.external_id == p.instagram_user_id,
            ),
        )
        .outerjoin(
            DISCOVERY,
            sa.and_(
                d.user_id == p.user_id,
                d.observed_meta_id == p.instagram_user_id,
                d.identity_context == context,
                sa.func.lower(d.username)
                == sa.func.lower(p.instagram_username),
            ),
        )
        .subquery()
    )
