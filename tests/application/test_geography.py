"""Tests for geography parsing and blogger matching.

No hardcoded region/city dictionaries; cities are arbitrary worldwide.
"""

import pytest

from ugc_bot.application.geography import (
    GeographySpec,
    get_cities_list_for_miniapp,
    get_geometry_queries_from_spec,
    has_unspecified_geography,
    invalid_order_geography,
    normalize_geo_token,
    parse_geography,
)


@pytest.mark.parametrize(
    "value", ["любой", "  В Любом. ", "Казань, любой город", "anywhere"]
)
def test_unspecified_geography_is_detected(value):
    assert has_unspecified_geography(value)


@pytest.mark.parametrize(
    "value", ["Россия", "Казань", "Казахстан", "Весь мир", None]
)
def test_existing_geography_options_are_distinct_from_unspecified_text(value):
    assert not has_unspecified_geography(value)


class TestNormalizeGeoToken:
    """Tests for normalize_geo_token."""

    def test_strip_lower(self) -> None:
        """Strip and lower case."""
        assert normalize_geo_token("  Казань  ") == "казань"
        assert normalize_geo_token("МОСКВА") == "москва"

    def test_yo_to_e(self) -> None:
        """Replace ё with е."""
        assert normalize_geo_token("Ёлка") == "елка"
        assert normalize_geo_token("берёза") == "береза"

    def test_empty(self) -> None:
        """Empty or whitespace returns empty string."""
        assert normalize_geo_token("") == ""
        assert normalize_geo_token("   ") == ""


class TestParseGeography:
    """Tests for parse_geography."""

    def test_none_or_empty_returns_none(self) -> None:
        """None or empty string returns None."""
        assert parse_geography(None) is None
        assert parse_geography("") is None
        assert parse_geography("   ") is None

    def test_world_phrases(self) -> None:
        """World phrases yield type world."""
        for phrase in ["весь мир", "МИР", "World", "вся планета"]:
            spec = parse_geography(phrase)
            assert spec is not None
            assert spec.type == "world"
            assert spec.values == []

    def test_any_non_world_yields_places(self) -> None:
        """Any input that is not world phrase yields type places (no dicts)."""
        spec = parse_geography("РФ")
        assert spec is not None
        assert spec.type == "places"
        assert spec.values == ["рф"]

        spec = parse_geography("Казань")
        assert spec is not None
        assert spec.type == "places"
        assert spec.values == ["казань"]

        spec = parse_geography("Berlin")
        assert spec is not None
        assert spec.type == "places"
        assert spec.values == ["berlin"]

        spec = parse_geography("USA")
        assert spec is not None
        assert spec.type == "places"
        assert spec.values == ["usa"]

        spec = parse_geography("Татарстан")
        assert spec is not None
        assert spec.type == "places"
        assert spec.values == ["татарстан"]

    def test_multiple_places_comma(self) -> None:
        """Multiple places separated by comma."""
        spec = parse_geography("Казань, Москва")
        assert spec is not None
        assert spec.type == "places"
        assert set(spec.values) == {"казань", "москва"}

    def test_multiple_places_slash(self) -> None:
        """Multiple places separated by slash."""
        spec = parse_geography("Москва / СПб")
        assert spec is not None
        assert spec.type == "places"
        assert set(spec.values) == {"москва", "спб"}

    def test_multiple_places_and(self) -> None:
        """Multiple places with ' и '."""
        spec = parse_geography("Казань и Москва")
        assert spec is not None
        assert spec.type == "places"
        assert set(spec.values) == {"казань", "москва"}

    def test_extra_whitespace_normalized(self) -> None:
        """Extra whitespace is collapsed."""
        spec = parse_geography("  Казань  ,   Москва  ")
        assert spec is not None
        assert spec.type == "places"
        assert set(spec.values) == {"казань", "москва"}


class TestGetGeometryQueriesFromSpec:
    """Tests for get_geometry_queries_from_spec (world/places only)."""

    def test_world_returns_empty(self) -> None:
        """World spec returns no queries."""
        assert (
            get_geometry_queries_from_spec(
                GeographySpec(type="world", values=[])
            )
            == []
        )

    def test_places_returns_global_queries(self) -> None:
        """Places spec returns (query, None, '') for each value."""
        assert get_geometry_queries_from_spec(
            GeographySpec(type="places", values=["berlin", "paris"])
        ) == [("berlin", None, ""), ("paris", None, "")]

    def test_places_single_value(self) -> None:
        """Single place returns one tuple."""
        assert get_geometry_queries_from_spec(
            GeographySpec(type="places", values=["казань"])
        ) == [("казань", None, "")]


class TestGetCitiesListForMiniapp:
    """Tests for get_cities_list_for_miniapp (no hardcoded list)."""

    def test_returns_empty_list(self) -> None:
        """Returns empty list; cities are arbitrary worldwide."""
        cities = get_cities_list_for_miniapp()
        assert cities == []


@pytest.mark.parametrize(
    "value", [", /", "Россия и весь мир", "World, London", "любой город"]
)
def test_invalid_area_cannot_expand_dispatch(value):
    assert invalid_order_geography(value)


def test_world_is_explicit_and_repeated_places_are_resolved_once():
    assert not invalid_order_geography("Весь мир")
    assert invalid_order_geography("Весь мир", allow_world=False)
    assert not invalid_order_geography(" ")
    spec = parse_geography("Орёл И Тула, ОРЕЛ / Тула")
    assert spec
    assert get_geometry_queries_from_spec(spec) == [
        ("орел", None, ""),
        ("тула", None, ""),
    ]


class TestParseGeographyEdgeCases:
    """Additional edge cases for parse_geography (lines 59, uncovered)."""

    def test_separator_only_returns_none(self) -> None:
        """Text that splits into empty tokens returns None (line 59)."""
        result = parse_geography(",,,")
        assert result is None

    def test_only_commas_returns_none(self) -> None:
        """Text that is only comma/slash separators returns None (line 59)."""
        result = parse_geography(",,, / ,")
        assert result is None


class TestGetGeometryQueriesEdgeCases:
    """Tests for get_geometry_queries_from_spec edge case (line 118)."""

    def test_places_spec_with_empty_values_returns_empty_list(self) -> None:
        """GeographySpec type='places' and empty values returns []."""
        spec = GeographySpec(type="places", values=[])
        result = get_geometry_queries_from_spec(spec)
        assert result == []
