"""Instagram metrics for selection, directories and account views."""

import sqlalchemy as sa

from ugc_bot.infrastructure.db.instagram_discovery_models import DISCOVERY
from ugc_bot.infrastructure.db.instagram_maintenance_models import HEALTH
from ugc_bot.infrastructure.db.models import (
    BloggerProfileModel,
    InstagramStatsModel,
)


def instagram_metrics(context: str):
    """One row per creator. Never use a collection attempt as an observation."""
    if not context.strip():
        raise ValueError("Instagram identity context required")
    p, s = BloggerProfileModel, InstagramStatsModel
    h, d = HEALTH.c, DISCOVERY.c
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
    graph = sa.and_(
        p.instagram_followers_count >= 0, current(p.instagram_stats_fetched_at)
    )
    discovery = sa.and_(
        d.followers_count >= 0, current(d.followers_observed_at)
    )
    use_discovery = sa.and_(
        discovery,
        sa.or_(
            graph.is_not(True),
            p.instagram_stats_fetched_at.is_(None),
            d.followers_observed_at > p.instagram_stats_fetched_at,
        ),
    )
    historical = sa.and_(legacy, s.followers_count >= 0)

    def followers(discovered, primary, fallback):
        return sa.case(
            (use_discovery, discovered),
            (graph, primary),
            (historical, fallback),
        )

    return (
        sa.select(
            p.user_id,
            p.instagram_user_id.label("meta_id"),
            followers(
                d.followers_count,
                p.instagram_followers_count,
                s.followers_count,
            ).label("followers"),
            followers(
                d.followers_observed_at,
                p.instagram_stats_fetched_at,
                h.metrics_observed_at,
            ).label("observed_at"),
            followers(
                "meta_business_discovery", "instagram_graph_api", s.provider
            ).label("source"),
            sa.case(
                (
                    sa.and_(d.media_count >= 0, current(d.media_observed_at)),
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
