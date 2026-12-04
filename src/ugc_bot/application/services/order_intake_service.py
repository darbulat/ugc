"""One caller transaction persists the requested service before any send."""

from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4, uuid5

from ugc_bot.application.financial_ports import Clock
from ugc_bot.application.native_principal_ports import (
    AuthenticatedMessengerPrincipal,
    require_current_principal,
)
from ugc_bot.application.order_intake_ports import OrderIntakeRepository
from ugc_bot.application.ports import TransactionManager
from ugc_bot.application.services.financial_policy_service import (
    FinancialPolicyReader,
    FinancialPolicyService,
)
from ugc_bot.application.services.order_image_service import OrderImageService
from ugc_bot.application.services.order_service import OrderService
from ugc_bot.config import FinancialConfig
from ugc_bot.domain.browser_checkout import (
    consultation_payment_url,
    order_payment_url,
)
from ugc_bot.domain.financial import utc
from ugc_bot.domain.financial_policy_versions import (
    PILOT_POLICY_VERSION,
    PUBLIC_POLICY_VERSION,
)
from ugc_bot.domain.order_intake import (
    CONSULTATION_MINOR,
    AccompanimentLead,
    EligibleOrderPolicies,
    EligibleOrderPolicy,
    IntakeClient,
    IntakeItem,
    OrderIntakeCommand,
    OrderIntakeReceipt,
    OrderIntakeResult,
)


def _matching_receipt_hashes(command, result):
    matching_hashes = {command.payload_hash}
    legacy = (
        command.position_count == 30
        and command.image_token is None
        and len(result.items) == 30
    )
    if legacy:
        matching_hashes.add(command.legacy_payload_hash)
    # Preserve retries of bot briefs saved before geography was separated
    # from the Mini App's exact city filter.
    target = command.targeting
    if target is not None and target.geography is not None:
        prior = replace(
            command,
            targeting=replace(target, city=target.geography, geography=None),
        )
        matching_hashes.add(prior.payload_hash)
        if legacy:
            matching_hashes.add(prior.legacy_payload_hash)
    return matching_hashes


@dataclass
class OrderIntakeService:
    repository: OrderIntakeRepository
    orders: OrderService
    policies: FinancialPolicyReader
    transactions: TransactionManager
    clock: Clock
    config: FinancialConfig
    image_service: OrderImageService | None = None
    consultation_public_base_url: str = ""
    consultation_payment_ready: bool = False
    combined_checkout_ready: bool = False
    publication_results_client_id: UUID | None = None

    @property
    def consultation_available(self) -> bool:
        return (
            self.consultation_payment_ready and self.config.consultation_enabled
        )

    def consultation_link(self, result: OrderIntakeResult) -> str | None:
        return consultation_payment_url(
            self.consultation_public_base_url, result.consultation_token
        )

    def checkout_link(self, result: OrderIntakeResult) -> str | None:
        return order_payment_url(
            self.consultation_public_base_url, result.checkout_token
        )

    async def eligible_policies(
        self,
        client_id: UUID,
        *,
        principal: AuthenticatedMessengerPrincipal | None = None,
    ) -> EligibleOrderPolicies:
        async with self.transactions.transaction() as session:
            client = await self.repository.lock_client(
                client_id, session=session
            )
            require_current_principal(
                principal,
                client_id,
                client.client_id if client else None,
                client.telegram_id if client else None,
                client.max_id if client else None,
            )
            if (
                client is None
                or client.status != "active"
                or not client.is_advertiser
            ):
                raise PermissionError("active_advertiser_required")
            paused = (
                not self.config.core_enabled
                or not self.config.new_orders_enabled
                or (
                    getattr(self.config, "combined_checkout_enabled", False)
                    and not self.combined_checkout_ready
                )
            )
            if paused or client.country != "ru" or client.currency != "RUB":
                return EligibleOrderPolicies(client.currency, paused, ())
            now = utc(self.clock.now())
            gate = FinancialPolicyService(self.config)
            result = []
            versions = await self.repository.policy_versions(
                now, session=session
            )
            pilot_superseded = (
                PILOT_POLICY_VERSION in versions
                and await self._pilot_superseded(now, session=session)
            )
            for version in versions:
                if version == PILOT_POLICY_VERSION and pilot_superseded:
                    continue
                try:
                    policy = await self.policies.load(version, session=session)
                    approved = gate.validate_for_capture(
                        policy=policy,
                        client_id=client_id,
                        order_created_at=now,
                        financial_version=version,
                        # Eligibility checks no customer deadline or quote.
                        # Actual creation independently validates supplied due.
                        selection_due_at=now + timedelta(seconds=1),
                        currency=client.currency,
                        captured_at=now,
                    )
                except ValueError:
                    continue
                assert approved.effective_from is not None
                assert approved.selection_refund_window is not None
                assert approved.terms_reference is not None
                result.append(
                    EligibleOrderPolicy(
                        approved.version,
                        approved.terms_reference,
                        utc(approved.effective_from),
                        int(approved.selection_refund_window.total_seconds()),
                        approved.selection_minor,
                        approved.accompaniment_minor,
                    )
                )
            return EligibleOrderPolicies(
                client.currency,
                paused,
                tuple(result),
                funnel_tracking=True if result else None,
                consultation_minor=(
                    CONSULTATION_MINOR
                    if result and self.consultation_available
                    else None
                ),
            )

    async def create(
        self,
        command: OrderIntakeCommand,
        *,
        principal: AuthenticatedMessengerPrincipal | None = None,
    ) -> OrderIntakeResult:
        if not self.config.core_enabled:
            raise ValueError("financial_disabled")
        repo = self.repository
        async with self.transactions.transaction() as session:
            client = await repo.lock_client(command.client_id, session=session)
            require_current_principal(
                principal,
                command.client_id,
                client.client_id if client else None,
                client.telegram_id if client else None,
                client.max_id if client else None,
            )
            if (
                client is None
                or client.status != "active"
                or not client.is_advertiser
            ):
                raise PermissionError("active_advertiser_required")
            await repo.lock_operation(
                command.client_id, command.operation_key, session=session
            )
            previous = await repo.get_receipt(
                command.client_id, command.operation_key, session=session
            )
            if previous is not None:
                if (
                    previous.payload_hash != command.payload_hash
                    and previous.payload_hash
                    not in _matching_receipt_hashes(command, previous.result)
                ):
                    raise ValueError("idempotency_payload_conflict")
                return previous.result
            self._require_new_order_allowed(client)
            await self._validate_result_deadline(command, principal, session)
            if (
                command.consultation_requested
                and not self.consultation_available
            ):
                raise ValueError("consultation_unavailable")
            combined = getattr(self.config, "combined_checkout_enabled", False)
            if combined and not self.combined_checkout_ready:
                raise ValueError("combined_checkout_unavailable")
            if command.policy_version == PILOT_POLICY_VERSION:
                # Coordinate with publication of the replacement version.
                await self.policies.lock_version(
                    PUBLIC_POLICY_VERSION, session=session
                )
            now = utc(self.clock.now())
            if (
                command.policy_version == PILOT_POLICY_VERSION
                and await self._pilot_superseded(now, session=session)
            ):
                raise ValueError("pilot_policy_superseded")
            policy = await self.policies.load(
                command.policy_version, session=session
            )
            extra = self._order_fields(command)
            _, quote = await self.orders.create_financial_order(
                order_id=command.order_id,
                position_count=command.position_count,
                advertiser_id=command.client_id,
                order_type=command.order_type,
                product_link=command.product_link,
                offer_text=command.offer_text,
                barter_description=command.barter_description,
                price=float(command.honorarium),
                policy=policy,
                order_created_at=now,
                now=now,
                selection_due_at=command.selection_due_at,
                currency=client.currency,
                accompaniment_ordinals=command.accompaniment_ordinals
                or frozenset(),
                client_contact_reference=command.contact_reference,
                idempotency_key=command.operation_key,
                session=session,
                **extra,
            )
            await self._save_result_deadline(command, session)
            await self._bind_image(command, session, principal)
            lead_id = (
                uuid5(command.request_id, "accompaniment")
                if command.accompaniment_ordinals
                else None
            )
            result = OrderIntakeResult(
                command.request_id,
                quote.order_id,
                now,
                quote.currency,
                quote.policy_version,
                quote.selection_due_at,
                quote.terms_reference,
                tuple(
                    IntakeItem(
                        i.paid_item_id,
                        i.ordinal,
                        i.selection_minor,
                        i.accompaniment_minor,
                    )
                    for i in quote.items
                ),
                lead_id,
                combined_checkout=combined,
                checkout_token=uuid4() if combined else None,
                consultation_minor=CONSULTATION_MINOR
                if command.consultation_requested
                else 0,
                consultation_token=uuid4()
                if command.consultation_requested
                else None,
                targeting=(
                    command.targeting.payload()
                    | {"platforms": list(command.targeting.platforms)}
                    if command.targeting
                    else None
                ),
            )
            lead = (
                AccompanimentLead(
                    lead_id,
                    command.request_id,
                    quote.order_id,
                    command.client_id,
                    now,
                    command.contact_reference,
                    tuple(sorted(command.accompaniment_ordinals or ())),
                )
                if lead_id
                else None
            )
            await repo.save(
                OrderIntakeReceipt(
                    command.client_id,
                    command.operation_key,
                    command.payload_hash,
                    result,
                ),
                lead,
                session=session,
            )
            if command.funnel_id is not None:
                await repo.record_funnel(
                    command.client_id,
                    command.funnel_id,
                    "created",
                    now,
                    order_id=result.order_id,
                    session=session,
                )
            return result

    def _require_new_order_allowed(self, client: IntakeClient) -> None:
        if not client.agreement_confirmed:
            raise PermissionError("registration_agreement_required")
        if not self.config.new_orders_enabled:
            raise ValueError("financial_disabled")
        if client.country != "ru" or client.currency != "RUB":
            raise ValueError("unpublished_currency")

    async def _pilot_superseded(self, now, *, session):
        policy = await self.policies.load(
            PUBLIC_POLICY_VERSION, session=session
        )
        if policy is None:
            return False
        approved, effective = FinancialPolicyService._approved_policy(
            policy, PUBLIC_POLICY_VERSION
        )
        return (
            approved.all_clients
            and approved.terms_reference
            == f"https://bot.usemycontent.ru/financial-policy/{PUBLIC_POLICY_VERSION}.html"
            and effective <= now
        )

    async def publication_pilot_available(self, client_id: UUID) -> bool:
        if self.publication_results_client_id != client_id:
            return False
        async with self.transactions.transaction() as session:
            return not await self.repository.has_publication_pilot_order(
                client_id, session=session
            )

    async def _validate_result_deadline(self, command, principal, session):
        from ugc_bot.domain.publication_results import uses_publication_results

        pilot = (
            principal is not None
            and principal.platform == "telegram"
            and uses_publication_results(
                self.publication_results_client_id,
                command.client_id,
                command.order_type,
            )
            and not await self.repository.has_publication_pilot_order(
                command.client_id, session=session
            )
        )
        if pilot and command.result_days is None:
            raise ValueError("invalid_result_days")
        if not pilot and command.result_days is not None:
            raise ValueError("publication_results_unavailable")

    async def _save_result_deadline(self, command, session):
        if command.result_days is not None:
            await self.repository.set_result_days(
                command.order_id,
                command.client_id,
                command.result_days,
                session=session,
            )

    @staticmethod
    def _order_fields(command):
        extra: dict[str, Any] = {}
        if command.image_token is not None:
            extra["product_photo_file_id"] = (
                f"order-image:{command.image_token}"
            )
        if command.targeting is not None:
            extra["targeting"] = command.targeting
        return extra

    async def _bind_image(self, command, session, principal):
        if command.image_token is None:
            return
        if self.image_service is None:
            raise ValueError("image_upload_unavailable")
        await self.image_service.bind(
            command.client_id,
            command.image_token,
            command.order_id,
            session=session,
            principal=principal,
        )

    async def _funnel_actor(self, actor_id, principal, session):
        actor = await self.repository.lock_client(actor_id, session=session)
        require_current_principal(
            principal,
            actor_id,
            actor.client_id if actor else None,
            actor.telegram_id if actor else None,
            actor.max_id if actor else None,
        )
        if actor is None or actor.status != "active":
            raise PermissionError("active_advertiser_required")
        return actor

    async def record_funnel(
        self, actor_id, funnel_id, stage, *, principal=None
    ):
        if (
            not isinstance(funnel_id, UUID)
            or not funnel_id.int
            or stage not in {"opened", "brief", "filters", "package"}
        ):
            raise ValueError("invalid_intake_funnel_stage")
        async with self.transactions.transaction() as session:
            actor = await self._funnel_actor(actor_id, principal, session)
            if not actor.is_advertiser:
                raise PermissionError("active_advertiser_required")
            await self.repository.record_funnel(
                actor_id,
                funnel_id,
                stage,
                utc(self.clock.now()),
                session=session,
            )
            return {"recorded": True}

    async def funnel_report(self, actor_id, *, principal=None):
        async with self.transactions.transaction() as session:
            actor = await self._funnel_actor(actor_id, principal, session)
            if not actor.is_admin:
                raise PermissionError("intake_admin_required")
            return await self.repository.funnel_report(session=session)
