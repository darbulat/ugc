"""Service for blogger registration."""

from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from typing import Any, Optional
from uuid import UUID

from ugc_bot.application.errors import (
    BloggerRegistrationError,
    UserNotFoundError,
)
from ugc_bot.application.geography import normalize_geo_token
from ugc_bot.application.ports import (
    BloggerProfileRepository,
    CountryRepository,
    GeocoderPort,
    TransactionManager,
    UserRepository,
)
from ugc_bot.application.services.geocoder import wkt_multipoint_from_lat_lon
from ugc_bot.application.services.referral_service import ReferralService
from ugc_bot.domain.entities import BloggerProfile
from ugc_bot.domain.enums import AudienceGender, BloggerGender, WorkFormat
from ugc_bot.infrastructure.db.session import with_optional_tx


def creator_price_options(max_price: float) -> list[int]:
    """Optional entry shortcuts in the profile currency, never a default."""
    return [amount for amount in (500, 1000, 2000) if amount <= max_price]


def _validate_blogger_input(
    instagram_url: str,
    city: str,
    audience_geo: str,
    audience_age_min: int,
    audience_age_max: int,
    price: float,
) -> tuple[str, str, str]:
    """Validate blogger input. Returns (instagram_url, city, geo)."""
    instagram_url_clean = instagram_url.strip()
    if not instagram_url_clean:
        raise BloggerRegistrationError("Instagram URL is required.")

    city_clean = city.strip()
    if not city_clean:
        raise BloggerRegistrationError("City is required.")

    audience_geo_clean = audience_geo.strip()
    if not audience_geo_clean:
        raise BloggerRegistrationError("Audience geo is required.")

    if audience_age_min <= 0 or audience_age_max <= 0:
        raise BloggerRegistrationError("Audience age must be positive.")
    if audience_age_max < audience_age_min:
        raise BloggerRegistrationError("Age max must be >= age min.")

    if price <= 0:
        raise BloggerRegistrationError("Price must be positive.")

    return instagram_url_clean, city_clean, audience_geo_clean


def preserve_saved_blogger_location(
    profile: BloggerProfile | None,
    requested: bool | None,
    *,
    city: str,
    region: str | None,
    country: str | None,
) -> bool:
    if profile is None or not profile.location_geometry:
        return False
    if requested is not None:
        return requested
    # Older Mini App pages send the saved city without a location flag.
    return (
        city.strip() == profile.city
        and region in (None, profile.region)
        and country in (None, profile.country)
    )


async def _resolve_location_and_geocoder_details(
    geocoder: Optional[GeocoderPort],
    city: str,
    region: Optional[str] = None,
    country: Optional[str] = None,
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Return (wkt_geometry, region_from_geocoder, country_from_geocoder).

    Uses geocode_with_details; returns (None, None, None) when unavailable
    or when the result is not a populated place (city, town, village, etc.).
    """
    if geocoder is None or not city.strip():
        return (None, None, None)
    details = await geocoder.geocode_with_details(
        city.strip(), region=region, country=country
    )
    if details is None:
        return (None, None, None)
    lat, lon, place_class, place_type, region_geo, country_geo = details
    if not geocoder.accepts_as_place_or_region(place_class, place_type):
        return (None, None, None)
    wkt = wkt_multipoint_from_lat_lon(lat, lon)
    return (wkt, region_geo, country_geo)


@dataclass(slots=True)
class UpdateBloggerProfileResult:
    """Result of update_blogger_profile.

    profile is None if not found or not saved.
    """

    profile: Optional[BloggerProfile]
    location_geometry_resolved: bool = True


@dataclass(slots=True)
class BloggerRegistrationService:
    """Register blogger profiles with validation."""

    user_repo: UserRepository
    blogger_repo: BloggerProfileRepository
    referral_service: Optional[ReferralService] = None
    metrics_collector: Optional[Any] = None
    transaction_manager: TransactionManager | None = None
    geocoder: Optional[GeocoderPort] = None
    country_repo: Optional[CountryRepository] = None

    async def work_cities(self, user_id: UUID) -> list[dict]:
        return await self.blogger_repo.work_cities(user_id, session=None)

    async def get_profile_by_instagram_url(
        self, instagram_url: str
    ) -> BloggerProfile | None:
        """Fetch blogger profile by Instagram URL in a transaction."""

        async def _run(session: object | None):
            return await self.blogger_repo.get_by_instagram_url(
                instagram_url, session=session
            )

        return await with_optional_tx(self.transaction_manager, _run)

    async def get_profile_by_instagram_username(
        self, username: str
    ) -> BloggerProfile | None:
        """Fetch blogger profile by Instagram username."""

        async def _run(session: object | None):
            return await self.blogger_repo.get_by_instagram_username(
                username, session=session
            )

        return await with_optional_tx(self.transaction_manager, _run)

    async def resolve_city_from_location(
        self, lat: float, lon: float
    ) -> Optional[tuple[str, Optional[str], Optional[str]]]:
        """Reverse geocode (lat, lon) to (city, region, country)."""
        if self.geocoder is None:
            return None
        return await self.geocoder.reverse_geocode(lat, lon)

    async def resolve_city_identity(
        self, query: str
    ) -> tuple[str, str | None, str] | None:
        """Look up the canonical city name, region and country."""
        if self.geocoder is None:
            return None
        details = await self.geocoder.geocode_with_details(query)
        if details is None:
            return None
        lat, lon, place_class, place_type, _, _ = details
        if not self.geocoder.accepts_as_place_or_region(
            place_class, place_type
        ):
            return None
        result = await self.resolve_city_from_location(lat, lon)
        if result is None:
            return None
        city, region, country = result
        if not country:
            return None
        token = normalize_geo_token(query.split(",", 1)[0])
        if token != normalize_geo_token(city) and token in {
            normalize_geo_token(region or ""),
            normalize_geo_token(country),
        }:
            return None
        return city, region, country

    async def resolve_city_to_coordinates(
        self,
        city: str,
        region: Optional[str] = None,
        country: Optional[str] = None,
    ) -> Optional[tuple[float, float, Optional[str], Optional[str]]]:
        """Geocode city name to (lat, lon, region, country) for map search."""
        if self.geocoder is None or not (city or "").strip():
            return None
        details = await self.geocoder.geocode_with_details(
            city.strip(), region=region, country=country
        )
        if details is None:
            return None
        lat, lon, _pc, _pt, region_geo, country_geo = details
        return (lat, lon, region_geo, country_geo)

    async def resolve_city_to_location(
        self,
        city: str,
        region: Optional[str] = None,
        country: Optional[str] = None,
    ) -> Optional[tuple[str, Optional[str], Optional[str]]]:
        """Resolve city name to (location_geometry_wkt, region, country).

        Uses geocoder (with cache when CachingGeocoder is used). Returns None
        when the city cannot be resolved to a populated place.
        """
        (
            wkt,
            region_geo,
            country_geo,
        ) = await _resolve_location_and_geocoder_details(
            self.geocoder, city, region=region, country=country
        )
        if wkt is None:
            return None
        return (wkt, region_geo, country_geo)

    async def register_blogger(
        self,
        user_id: UUID,
        instagram_url: str,
        city: str,
        topics: dict[str, Any],
        audience_gender: AudienceGender,
        audience_age_min: int,
        audience_age_max: int,
        audience_geo: str,
        price: float,
        barter: bool,
        work_format: WorkFormat,
        blogger_gender: BloggerGender,
        display_name: Optional[str] = None,
        telegram_username: Optional[str] = None,
        birth_date: Optional[date] = None,
        region: Optional[str] = None,
    ) -> BloggerProfile:
        """Create a blogger profile after validating input.

        Updates user.role_chosen_at and optionally user.username (display_name)
        and user.telegram (telegram_username) in the same transaction as
        profile creation.
        """

        async def _run(session: object | None) -> BloggerProfile:
            user = await self.user_repo.get_by_id(user_id, session=session)
            if user is None:
                raise UserNotFoundError(
                    "User not found for blogger registration."
                )

            instagram_url_clean, city_clean, audience_geo_clean = (
                _validate_blogger_input(
                    instagram_url,
                    city,
                    audience_geo,
                    audience_age_min,
                    audience_age_max,
                    price,
                )
            )

            existing_profile = await self.blogger_repo.get_by_instagram_url(
                instagram_url_clean, session=session
            )
            if existing_profile is not None:
                raise BloggerRegistrationError(
                    "Этот Instagram аккаунт уже зарегистрирован. "
                    "Пожалуйста, используйте другой аккаунт."
                )

            (
                location_geometry,
                region_nom,
                country_nom,
            ) = await _resolve_location_and_geocoder_details(
                self.geocoder, city_clean, region=region, country=None
            )
            profile_region = region_nom if region_nom is not None else region
            profile_country = country_nom if country_nom is not None else ""
            profile_currency = "RUB"
            user_country_code = getattr(user, "country", None) or ""
            if user_country_code and self.country_repo:
                country_obj = await self.country_repo.get_by_code(
                    user_country_code, session=session
                )
                if country_obj:
                    profile_currency = country_obj.currency_code
            now = datetime.now(timezone.utc)
            previous_profile = await self.blogger_repo.get_by_user_id(
                user_id, session=session
            )
            profile = BloggerProfile(
                user_id=user.user_id,
                instagram_url=instagram_url_clean,
                confirmed=False,
                city=city_clean,
                topics=topics,
                audience_gender=audience_gender,
                audience_age_min=audience_age_min,
                audience_age_max=audience_age_max,
                audience_geo=audience_geo_clean,
                price=price,
                barter=barter,
                work_format=work_format,
                updated_at=now,
                created_at=previous_profile.created_at
                or previous_profile.updated_at
                if previous_profile is not None
                else now,
                blogger_gender=blogger_gender,
                birth_date=birth_date,
                region=profile_region,
                location_geometry=location_geometry,
                country=profile_country,
                currency=profile_currency,
                agreement_confirmed_at=now,
            )
            await self.blogger_repo.save(profile, session=session)

            role_chosen_at = (
                now if user.role_chosen_at is None else user.role_chosen_at
            )
            username = (
                display_name.strip()
                if display_name and display_name.strip()
                else user.username
            )
            telegram = (
                telegram_username
                if telegram_username is not None
                else user.telegram
            )
            updated_user = replace(
                user,
                username=username,
                role_chosen_at=role_chosen_at,
                telegram=telegram,
            )
            await self.user_repo.save(updated_user, session=session)

            if self.referral_service:
                await self.referral_service.create_binding_from_pending(
                    creator_user_id=user_id,
                    session=session,
                )

            if self.metrics_collector:
                with suppress(Exception):
                    self.metrics_collector.record_blogger_registration(
                        str(user.user_id)
                    )

            return profile

        return await with_optional_tx(self.transaction_manager, _run)

    async def save_blogger_before_agreement(
        self,
        user_id: UUID,
        instagram_url: str,
        city: str,
        topics: dict[str, Any],
        audience_gender: AudienceGender,
        audience_age_min: int,
        audience_age_max: int,
        audience_geo: str,
        price: float,
        barter: bool,
        work_format: WorkFormat,
        blogger_gender: BloggerGender,
        display_name: Optional[str] = None,
        telegram_username: Optional[str] = None,
        birth_date: Optional[date] = None,
        region: Optional[str] = None,
        location_geometry: Optional[str] = None,
        country: Optional[str] = None,
        phone: Optional[str] = None,
        preserve_location: bool | None = False,
        work_cities: list[dict] | None = None,
    ) -> BloggerProfile:
        """Save blogger profile and update user before consent confirmation.

        Does not set agreement_confirmed_at and does not run referral/metrics.
        When location_geometry is provided (e.g. from shared geolocation), it is
        used as-is and country is taken from the country argument.
        """

        async def _run(session: object | None) -> BloggerProfile:
            user = await self.user_repo.get_by_id(user_id, session=session)
            if user is None:
                raise UserNotFoundError(
                    "User not found for blogger registration."
                )

            instagram_url_clean, city_clean, audience_geo_clean = (
                _validate_blogger_input(
                    instagram_url,
                    city,
                    audience_geo,
                    audience_age_min,
                    audience_age_max,
                    price,
                )
            )

            existing_by_url = await self.blogger_repo.get_by_instagram_url(
                instagram_url_clean, session=session
            )
            if (
                existing_by_url is not None
                and existing_by_url.user_id != user.user_id
            ):
                raise BloggerRegistrationError(
                    "Этот Instagram аккаунт уже зарегистрирован. "
                    "Пожалуйста, используйте другой аккаунт."
                )

            existing_profile = await self.blogger_repo.get_by_user_id(
                user_id, session=session
            )

            geom_wkt: Optional[str]
            if location_geometry is not None:
                geom_wkt = location_geometry
                profile_region = region
                profile_country = (country or "").strip()
            elif (
                existing_profile is not None
                and preserve_saved_blogger_location(
                    existing_profile,
                    preserve_location,
                    city=city_clean,
                    region=region,
                    country=country,
                )
            ):
                city_clean = existing_profile.city
                geom_wkt = existing_profile.location_geometry
                profile_region = existing_profile.region
                profile_country = existing_profile.country
            else:
                (
                    geom_wkt,
                    region_nom,
                    country_nom,
                ) = await _resolve_location_and_geocoder_details(
                    self.geocoder, city_clean, region=region, country=None
                )
                profile_region = (
                    region_nom if region_nom is not None else region
                )
                profile_country = country_nom if country_nom is not None else ""
            profile_currency = "RUB"
            user_country_code = getattr(user, "country", None) or ""
            if user_country_code and self.country_repo:
                country_obj = await self.country_repo.get_by_code(
                    user_country_code, session=session
                )
                if country_obj:
                    profile_currency = country_obj.currency_code
            if existing_profile is not None:
                profile = replace(
                    existing_profile,
                    instagram_url=instagram_url_clean,
                    confirmed=False
                    if instagram_url_clean != existing_profile.instagram_url
                    else existing_profile.confirmed,
                    city=city_clean,
                    topics=topics,
                    audience_gender=audience_gender,
                    audience_age_min=audience_age_min,
                    audience_age_max=audience_age_max,
                    audience_geo=audience_geo_clean,
                    price=price,
                    barter=barter,
                    work_format=work_format,
                    updated_at=datetime.now(timezone.utc),
                    blogger_gender=blogger_gender,
                    birth_date=birth_date,
                    region=profile_region,
                    location_geometry=geom_wkt,
                    country=profile_country,
                    currency=profile_currency,
                    phone=phone,
                )
            else:
                profile = BloggerProfile(
                    user_id=user.user_id,
                    instagram_url=instagram_url_clean,
                    confirmed=False,
                    city=city_clean,
                    topics=topics,
                    audience_gender=audience_gender,
                    audience_age_min=audience_age_min,
                    audience_age_max=audience_age_max,
                    audience_geo=audience_geo_clean,
                    price=price,
                    barter=barter,
                    work_format=work_format,
                    updated_at=datetime.now(timezone.utc),
                    blogger_gender=blogger_gender,
                    birth_date=birth_date,
                    region=profile_region,
                    location_geometry=geom_wkt,
                    country=profile_country,
                    currency=profile_currency,
                    phone=phone,
                )
            await self.blogger_repo.save(profile, session=session)
            if work_cities is not None:
                await self.blogger_repo.replace_work_cities(
                    user_id, work_cities, session=session
                )

            now = datetime.now(timezone.utc)
            role_chosen_at = (
                now if user.role_chosen_at is None else user.role_chosen_at
            )
            username = (
                display_name.strip()
                if display_name and display_name.strip()
                else user.username
            )
            telegram = (
                telegram_username
                if telegram_username is not None
                else user.telegram
            )
            updated_user = replace(
                user,
                username=username,
                role_chosen_at=role_chosen_at,
                telegram=telegram,
            )
            await self.user_repo.save(updated_user, session=session)
            return profile

        return await with_optional_tx(self.transaction_manager, _run)

    async def confirm_blogger_agreement(
        self,
        user_id: UUID,
        telegram_username: Optional[str] = None,
    ) -> None:
        """Confirm agreement: set agreement_confirmed_at on the profile."""

        async def _run(session: object | None) -> None:
            user = await self.user_repo.get_by_id(user_id, session=session)
            if user is None:
                raise UserNotFoundError(
                    "User not found for agreement confirmation."
                )
            now = datetime.now(timezone.utc)
            profile = await self.blogger_repo.get_by_user_id(
                user_id, session=session
            )
            if profile is not None:
                updated_profile = replace(profile, agreement_confirmed_at=now)
                await self.blogger_repo.save(updated_profile, session=session)

            telegram = (
                telegram_username
                if telegram_username is not None
                else user.telegram
            )
            if telegram != user.telegram:
                updated_user = replace(user, telegram=telegram)
                await self.user_repo.save(updated_user, session=session)

            if self.referral_service:
                await self.referral_service.create_binding_from_pending(
                    creator_user_id=user_id,
                    session=session,
                )

            if self.metrics_collector:
                with suppress(Exception):
                    self.metrics_collector.record_blogger_registration(
                        str(user.user_id)
                    )

        await with_optional_tx(self.transaction_manager, _run)

    async def update_blogger_profile(
        self,
        user_id: UUID,
        *,
        instagram_url: Optional[str] = None,
        force_instagram_reverification: bool = False,
        city: Optional[str] = None,
        region: Optional[str] = None,
        location_geometry: Optional[str] = None,
        topics: Optional[dict[str, Any]] = None,
        audience_gender: Optional[AudienceGender] = None,
        audience_age_min: Optional[int] = None,
        audience_age_max: Optional[int] = None,
        audience_geo: Optional[str] = None,
        price: Optional[float] = None,
        barter: Optional[bool] = None,
        work_format: Optional[WorkFormat] = None,
        blogger_gender: Optional[BloggerGender] = None,
        birth_date: Optional[date] = None,
        country: Optional[str] = None,
        work_cities: list[dict] | None = None,
    ) -> UpdateBloggerProfileResult:
        """Update blogger profile. When city is set without location_geometry,
        if geocoding does not resolve to a populated place, profile is not
        saved and location_geometry_resolved is False.
        """

        async def _run(
            session: object | None,
        ) -> UpdateBloggerProfileResult:
            profile = await self.blogger_repo.get_by_user_id(
                user_id, session=session
            )
            if profile is None:
                return UpdateBloggerProfileResult(profile=None)

            new_instagram_url = (
                instagram_url.strip()
                if instagram_url is not None
                else profile.instagram_url
            )
            instagram_changed = instagram_url is not None and (
                new_instagram_url != profile.instagram_url
                or force_instagram_reverification
            )
            new_city = city.strip() if city is not None else profile.city
            new_region = region if region is not None else profile.region
            if country is not None:
                new_country = (country or "").strip()
            else:
                new_country = profile.country or ""
            new_geometry = location_geometry
            if new_geometry is None and (
                city is not None or region is not None
            ):
                # Resolve by city name only; geocoder returns region/country.
                (
                    geom_wkt,
                    region_nom,
                    country_nom,
                ) = await _resolve_location_and_geocoder_details(
                    self.geocoder,
                    new_city,
                    region=None,
                    country=None,
                )
                if geom_wkt is None and city is not None:
                    return UpdateBloggerProfileResult(
                        profile=None,
                        location_geometry_resolved=False,
                    )
                new_geometry = geom_wkt
                if region_nom is not None:
                    new_region = region_nom
                if country is None and country_nom is not None:
                    new_country = country_nom
            if new_geometry is None and location_geometry is None:
                new_geometry = profile.location_geometry
            now = datetime.now(timezone.utc)
            updated = replace(
                profile,
                instagram_url=new_instagram_url,
                confirmed=False if instagram_changed else profile.confirmed,
                city=new_city,
                region=new_region,
                country=new_country,
                location_geometry=new_geometry,
                topics=topics if topics is not None else profile.topics,
                audience_gender=audience_gender
                if audience_gender is not None
                else profile.audience_gender,
                audience_age_min=audience_age_min
                if audience_age_min is not None
                else profile.audience_age_min,
                audience_age_max=audience_age_max
                if audience_age_max is not None
                else profile.audience_age_max,
                audience_geo=(
                    audience_geo.strip()
                    if audience_geo is not None
                    else profile.audience_geo
                ),
                price=price if price is not None else profile.price,
                barter=barter if barter is not None else profile.barter,
                work_format=work_format
                if work_format is not None
                else profile.work_format,
                updated_at=now,
                blogger_gender=blogger_gender
                if blogger_gender is not None
                else profile.blogger_gender,
                birth_date=birth_date
                if birth_date is not None
                else profile.birth_date,
            )
            await self.blogger_repo.save(updated, session=session)
            if work_cities is not None:
                await self.blogger_repo.replace_work_cities(
                    user_id, work_cities, session=session
                )
            return UpdateBloggerProfileResult(profile=updated)

        return await with_optional_tx(self.transaction_manager, _run)

    async def increment_wanted_to_change_terms_count(
        self, user_id: UUID
    ) -> None:
        """Increment wanted_to_change_terms_count (advertiser reason)."""

        async def _run(session: object | None) -> None:
            profile = await self.blogger_repo.get_by_user_id(
                user_id, session=session
            )
            if profile is None:
                return
            updated = replace(
                profile,
                wanted_to_change_terms_count=profile.wanted_to_change_terms_count
                + 1,
                updated_at=datetime.now(timezone.utc),
            )
            await self.blogger_repo.save(updated, session=session)

        await with_optional_tx(self.transaction_manager, _run)
