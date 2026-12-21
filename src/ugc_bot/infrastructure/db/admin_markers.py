"""Append-only admin flags. Lock the target row before writing a decision."""

from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import InstrumentedAttribute, Session

from ugc_bot.domain.enums import AuditAction, UserStatus
from ugc_bot.infrastructure.db.models import (
    AuditLogModel,
    OrderModel,
    UserModel,
)

TEST_ORDER_ENTITY = "order_test_marker"
ARCHIVE_ENTITY = "order_worklist_archive"
_SERVICE_ACCOUNT = "user_service_marker"


def latest_event(entity_id: UUID | InstrumentedAttribute[UUID], entity: str):
    return (
        select(AuditLogModel)
        .where(
            AuditLogModel.entity_type == entity,
            AuditLogModel.entity_id == entity_id,
        )
        .order_by(AuditLogModel.changed_at.desc(), AuditLogModel.id.desc())
        .limit(1)
    )


def record_flag(
    session: Session,
    entity_id: UUID,
    entity: str,
    key: str,
    value: bool,
    *,
    record_initial_false: bool = False,
) -> None:
    previous = session.scalar(latest_event(entity_id, entity))
    before = (
        previous.new_values.get(key, key == "visible")
        if previous
        else key == "visible"
    )
    if before == value and not (previous is None and record_initial_false):
        return
    changed_at = datetime.now(timezone.utc)
    if previous is not None:
        # Preserve event ordering when application clocks differ.
        last_change = previous.changed_at
        if last_change.tzinfo is None:
            last_change = last_change.replace(tzinfo=timezone.utc)
        changed_at = max(changed_at, last_change + timedelta(microseconds=1))
    session.add(
        AuditLogModel(
            entity_type=entity,
            entity_id=entity_id,
            action=AuditAction.UPDATE,
            old_values={key: before},
            new_values={key: value},
            changed_at=changed_at,
        )
    )


def is_service_account(user_id: InstrumentedAttribute[UUID]):
    return (
        latest_event(user_id, _SERVICE_ACCOUNT)
        .with_only_columns(AuditLogModel.new_values["service"].as_boolean())
        .correlate_except(AuditLogModel)
        .scalar_subquery()
        .is_(True)
    )


def set_service_account(session: Session, user_id: UUID, marked: bool) -> bool:
    user = session.get(UserModel, user_id, with_for_update=True)
    if user is None or user.status == UserStatus.DELETED:
        return False
    record_flag(session, user_id, _SERVICE_ACCOUNT, "service", marked)
    return True


def order_test_marker():
    return latest_event(OrderModel.order_id, TEST_ORDER_ENTITY).correlate(
        OrderModel
    )


def order_test_decision():
    """NULL means undecided, False is a confirmed real order."""
    return (
        order_test_marker()
        .with_only_columns(AuditLogModel.new_values["test"].as_boolean())
        .scalar_subquery()
    )


def is_test_order():
    return order_test_decision().is_(True)


def order_archived():
    return (
        latest_event(OrderModel.order_id, ARCHIVE_ENTITY)
        .with_only_columns(AuditLogModel.new_values["archived"].as_boolean())
        .correlate(OrderModel)
        .scalar_subquery()
        .is_(True)
    )
