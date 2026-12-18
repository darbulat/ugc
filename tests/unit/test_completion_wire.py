"""Strict commercial fields do not silently coerce financial/user decisions."""

import pytest
from pydantic import ValidationError

from ugc_bot.miniapp.order_intake_api import IntakeTargeting


@pytest.mark.parametrize(
    "values",
    [
        dict(min_age=True),
        dict(min_followers="100"),
        dict(max_age=18.5),
        dict(gender="unknown"),
        dict(min_age=30, max_age=20),
        dict(min_age=121),
        dict(extra="forged"),
        dict(city="весь мир"),
        dict(city="любой город"),
        dict(geography=", /"),
        dict(geography="весь мир"),
        dict(geography="Москва, весь мир"),
        dict(geography="Любой регион"),
        dict(geography="Казань", city="Москва"),
    ],
)
def test_targeting_wire_rejects_coercion_and_unknown_fields(values):
    with pytest.raises(ValidationError):
        IntakeTargeting.model_validate(values)


def test_targeting_wire_preserves_optional_exact_filters():
    assert IntakeTargeting.model_validate(
        dict(min_followers=1000, gender="f")
    ).model_dump() == dict(
        min_followers=1000,
        max_followers=None,
        min_age=None,
        max_age=None,
        gender="f",
        city=None,
        platforms=[],
        content_usage=None,
        brief_link=None,
        deadlines=None,
    )


def test_explicit_area_round_trips_without_changing_exact_city_requests():
    area = "Москва, Московская область"
    assert IntakeTargeting(geography=area).model_dump()["geography"] == area
    assert "geography" not in IntakeTargeting(city="Казань").model_dump()
