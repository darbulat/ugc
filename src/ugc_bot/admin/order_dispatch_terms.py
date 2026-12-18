"""Administrative dispatch edits separate from checkout and intake."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from uuid import UUID

from ugc_bot.application.geography import (
    invalid_order_geography,
    required_dispatch_city,
)
from ugc_bot.container import Container
from ugc_bot.domain.entities import Order
from ugc_bot.domain.enums import AuditAction, OrderStatus
from ugc_bot.infrastructure.db.models import AuditLogModel


class DispatchTermsError(ValueError):
    """A rejected edit suitable for reporting on the order editor."""


def _editable(order: Order | None) -> Order:
    if order is None or order.status == OrderStatus.DELETED:
        raise DispatchTermsError("missing")
    if order.financial_version is None:
        raise DispatchTermsError("unavailable")
    return order


def _validate_terms_changes(
    order: Order, geography: str, previous_geography: str, barter_only: bool
) -> tuple[bool, bool]:
    old_geography = (order.geography or "").strip()
    geography_changed = (
        geography != previous_geography and geography != old_geography
    )
    if geography_changed and previous_geography != old_geography:
        raise DispatchTermsError("stale")
    price_changed = barter_only and order.price != 0
    if price_changed and order.status not in (
        OrderStatus.NEW,
        OrderStatus.PENDING_MODERATION,
    ):
        raise DispatchTermsError("already_started")
    if price_changed and not (order.barter_description or "").strip():
        raise DispatchTermsError("barter_description")
    return geography_changed, price_changed


async def _geometry_for_edit(
    geography: str,
    resolve_geometry: Callable[[str | None], Awaitable[str | None]],
) -> str | None:
    try:
        async with asyncio.timeout(10):
            geometry = await resolve_geometry(geography or None)
    except (TimeoutError, ValueError):
        raise DispatchTermsError("geography") from None
    if required_dispatch_city(geography, has_area=bool(geometry)):
        raise DispatchTermsError("geography")
    return geometry


async def save_dispatch_terms(
    container: Container,
    order_id: UUID,
    *,
    geography: str,
    previous_geography: str,
    barter_only: bool,
    resolve_geometry: Callable[[str | None], Awaitable[str | None]],
) -> None:
    geography = geography.strip()
    if len(geography) > 200 or invalid_order_geography(geography):
        raise DispatchTermsError("geography")
    transactions = container.transaction_manager
    if transactions is None:
        raise DispatchTermsError("unavailable")
    repositories = container.build_repos()
    orders = repositories.get("order_repo")
    intake = repositories.get("order_intake_repo")
    if orders is None or intake is None:
        raise DispatchTermsError("unavailable")

    # Geocoding must never block concurrent responses on the order lock.
    previous_geography = previous_geography.strip()
    resolved = None
    if geography != previous_geography:
        _editable(await orders.get_by_id(order_id))
        resolved = await _geometry_for_edit(geography, resolve_geometry)
    async with transactions.transaction() as session:
        order = await orders.get_by_id_for_update(order_id, session=session)
        order = _editable(order)

        geography_changed, price_changed = _validate_terms_changes(
            order, geography, previous_geography.strip(), barter_only
        )
        if not geography_changed and not price_changed:
            return
        geometry = order.location_geometry
        if geography_changed:
            geometry = resolved
            if not await intake.use_order_geography(order_id, session=session):
                raise DispatchTermsError("missing_intake")
        updated = replace(
            order,
            geography=(geography or None)
            if geography_changed
            else order.geography,
            location_geometry=geometry,
            price=0.0 if price_changed else order.price,
        )
        await orders.save(updated, session=session)
        session.add(
            AuditLogModel(
                entity_type="order_dispatch_terms",
                entity_id=order_id,
                action=AuditAction.UPDATE,
                old_values={
                    "geography": order.geography,
                    "honorarium": str(order.price),
                },
                new_values={
                    "geography": updated.geography,
                    "honorarium": str(updated.price),
                },
            )
        )
