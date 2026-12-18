"""Geography parsing and matching for order-to-blogger filtering.

Order.geography: free-text place(s) or "whole world". No in-code dictionaries
for countries/regions; geocoder (Nominatim) is the single source of truth.
Cities are arbitrary worldwide.
"""

import re
from dataclasses import dataclass
from typing import Literal

GeographyType = Literal["world", "places"]

WORLD_PHRASES = frozenset(
    {"весь мир", "мир", "world", "вся планета", "планета", "глобально"}
)

GEO_TOKEN_SPLIT_RE = re.compile(r"[,/]+|\s+и\s+|\n+", re.IGNORECASE)
UNSPECIFIED_GEOGRAPHY = frozenset(
    {
        "любая",
        "любое",
        "любой",
        "любые",
        "любом",
        "любому",
        "в любом",
        "любая страна",
        "любой город",
        "в любом городе",
        "любой регион",
        "любая география",
        "не важно",
        "неважно",
        "без разницы",
        "без ограничений",
        "any",
        "anywhere",
        "any city",
        "any country",
    }
)


def normalize_geo_token(value: str) -> str:
    """Normalize a single geography token for comparison."""
    s = (value or "").strip().lower()
    s = re.sub(r"\s+", " ", s)
    s = s.replace("ё", "е")
    return s.strip()


def has_unspecified_geography(value: str | None) -> bool:
    return any(
        normalize_geo_token(part).strip(".!? ") in UNSPECIFIED_GEOGRAPHY
        for part in GEO_TOKEN_SPLIT_RE.split(value or "")
    )


def invalid_order_geography(
    raw: str | None, *, allow_world: bool = True
) -> bool:
    """Blank removes the filter. An explicit world option must stand alone."""
    if not (raw or "").strip():
        return False
    spec = parse_geography(raw)
    if spec is None or has_unspecified_geography(raw):
        return True
    if spec.type == "world":
        return not allow_world
    return bool(WORLD_PHRASES.intersection(spec.values))


def required_dispatch_city(
    geography: str | None, *, has_area: bool
) -> str | None:
    """Without boundaries a place must be backed by an exact city in intake."""
    label = (geography or "").strip()
    if not label or has_area or normalize_geo_token(label) in WORLD_PHRASES:
        return None
    return label


def parse_geography(raw: str | None) -> "GeographySpec | None":
    """
    Parse Order.geography into a spec: "world" or list of place tokens.

    No dictionary lookup. Whole-world phrases -> type world. Everything else
    -> split by separators, normalize, type places. Geocoder resolves later.
    Returns None for empty/whitespace input.
    """
    if raw is None:
        return None
    text = (raw or "").strip()
    if not text:
        return None

    normalized_full = normalize_geo_token(text)
    if normalized_full in WORLD_PHRASES:
        return GeographySpec(type="world", values=[])

    parts = GEO_TOKEN_SPLIT_RE.split(text)
    tokens = list(dict.fromkeys(filter(None, map(normalize_geo_token, parts))))
    if not tokens:
        return None

    return GeographySpec(type="places", values=tokens)


@dataclass(frozen=True)
class GeographySpec:
    """Parsed geography requirement for an order."""

    type: GeographyType
    values: list[str]


def get_geometry_queries_from_spec(
    spec: "GeographySpec",
) -> list[tuple[str, str | None, str]]:
    """Build list of (query, region, country) for geocoder to resolve polygons.

    World -> empty list. Places -> each value as (query, None, "") for
    global Nominatim search (no country hint).
    """
    if spec.type == "world":
        return []
    if spec.type == "places" and spec.values:
        return [(val, None, "") for val in spec.values]
    return []


def get_cities_list_for_miniapp() -> list[dict[str, str]]:
    """
    Return cities list for Mini App city picker.

    No hardcoded dictionary: cities are arbitrary worldwide. Returns empty
    list; use free-text city input or map/location picker instead.
    """
    return []
