"""Real templates with synthetic signed API and native host boundaries."""

from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from uuid import UUID

import pytest
from playwright.sync_api import Route, expect

from tests.e2e.miniapp_helpers import generate_init_data, reset_intake_storage
from tests.e2e.test_miniapp_design_system import (
    MiniAppNetwork,
    open_app,
    screenshot,
)

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(30)]
CLIENT = "22000000-0000-4000-8000-000000000001"
ORDER = "22000000-0000-4000-8000-000000000002"
POLICY = "actual-synthetic-approved-v1"
SIGNED = generate_init_data("test-token", 101, "synthetic_intake")


class SelectionNetwork(MiniAppNetwork):
    def __init__(self, locale="ru", *, paused=False):
        super().__init__("ru", registered=True)
        self.locale = locale
        self.paused = paused
        self.creates = []
        self.pending = []
        self.hold = False
        self.abort = False
        self.create_code = 200
        self.create_error = "synthetic rejected retry"
        self.selection_code = 200
        self.policies = [
            {
                "version": POLICY,
                "terms_reference": "https://example.test/actual-published-terms",
                "effective_from": "2026-10-22T00:00:00Z",
                "refund_window_seconds": 86400,
                "selection_minor": 50000,
                "accompaniment_minor": 120000,
                "position_count": 30,
                "currency": "RUB",
            }
        ]
        self.positions = [
            {
                "ordinal": 1,
                "paid_item_id": str(UUID(int=1)),
                "assignment_id": str(UUID(int=10)),
                "creator_id": str(UUID(int=11)),
                "instagram_url": "https://instagram.com/current_actual_synthetic",
                "selection_minor": 50000,
                "accompaniment_minor": 120000,
                "currency": "RUB",
                "delivery_state": "unknown",
                "delivered_at": None,
                "fulfilled_at": "2026-10-23T10:00:00Z",
                "current": True,
                "deliveries": [
                    {
                        "assignment_id": str(UUID(int=20)),
                        "creator_id": str(UUID(int=21)),
                        "instagram_url": "https://instagram.com/previous_actual_synthetic",
                        "accepted_at": "2026-10-23T10:00:00Z",
                        "current": False,
                    }
                ],
            }
        ]

    def created(self, payload):
        count = payload.get("position_count", 30)
        selected = payload.get("accompaniment_ordinals")
        if selected is None:
            selected = (
                list(range(1, count + 1))
                if payload["service_mode"] == "with_manager"
                else []
            )
        return {
            "request_id": str(UUID(int=30)),
            "order_id": ORDER,
            "requested_at": "2026-10-23T11:00:00Z",
            "currency": "RUB",
            "policy_version": POLICY,
            "selection_due_at": payload["selection_due_at"],
            "terms_reference": self.policies[0]["terms_reference"],
            "items": [
                {
                    "paid_item_id": str(UUID(int=n)),
                    "ordinal": n,
                    "selection_minor": 50000,
                    "accompaniment_minor": 120000 if n in selected else 0,
                }
                for n in range(1, count + 1)
            ],
            "lead_id": str(UUID(int=31)) if selected else None,
            "honorarium_payment": "paid_direct",
            "total_minor": 50000 * count + 120000 * len(selected),
            "selection_base_minor": 50000 * count,
        }

    def route(self, route: Route):
        path = urlparse(route.request.url).path
        if path == "/miniapp/api/me":
            route.fulfill(
                json={
                    "user_id": CLIENT,
                    "locale": self.locale,
                    "country": "ru",
                    "currency_code": "RUB",
                    "currency_symbol": "₽",
                    "has_advertiser_profile": self.registered,
                    "work_results_enabled": True,
                    "advertiser_profile": {
                        "agreement_confirmed": self.advertiser_agreed
                    }
                    if self.registered
                    else None,
                    "has_blogger_profile": False,
                    "is_manager": False,
                }
            )
            return
        if path.endswith("/checkout-status"):
            self.requests.append((path, route.request.post_data_json))
            route.fulfill(
                json={
                    "order_id": path.split("/")[-2],
                    "invoice_state": "not_requested",
                    "capture_state": "not_recorded",
                    "writes_paused": True,
                    "can_open": False,
                }
            )
            return
        if path == "/miniapp/api/financial/orders/policies":
            self.requests.append((path, route.request.post_data_json))
            route.fulfill(
                json={
                    "writes_paused": self.paused,
                    "currency": "RUB",
                    "policies": [] if self.paused else self.policies,
                }
            )
            return
        if path == "/miniapp/api/financial/orders":
            payload = route.request.post_data_json
            self.creates.append(payload)
            if self.abort:
                route.abort("failed")
            elif self.create_code != 200:
                route.fulfill(
                    status=self.create_code,
                    json={"detail": self.create_error},
                )
            elif self.hold:
                self.pending.append((route, payload))
            else:
                route.fulfill(json=self.created(payload))
            return
        if path == f"/miniapp/api/financial/orders/{ORDER}/selection":
            self.requests.append((path, route.request.post_data_json))
            if self.selection_code != 200:
                route.fulfill(
                    status=self.selection_code,
                    json={"detail": "synthetic selection unavailable"},
                )
                return
            route.fulfill(
                json={
                    "order_id": ORDER,
                    "policy_version": POLICY,
                    "positions": self.positions,
                    "waitlist_count": 3,
                    "writes_paused": self.paused,
                }
            )
            return
        super().route(route)


def fill(page, *, manager=False):
    page.locator("#intake-count-preset").select_option("30")
    page.locator("#intake-policy").select_option(POLICY)
    page.locator("#intake-product").fill("https://example.test/real-product")
    page.locator("#intake-brief").fill("Actual synthetic requested brief")
    page.locator("#intake-honorarium").fill("999.00")
    due = datetime.now(timezone.utc) + timedelta(days=3)
    page.locator("#intake-due").fill(due.strftime("%Y-%m-%dT%H:%M"))
    if manager:
        page.locator('input[name="intake-mode"][value="with_manager"]').check()


@pytest.mark.parametrize("platform", ["telegram", "max"])
@pytest.mark.parametrize(
    "locale,disclosure",
    [
        (
            "ru",
            "Подбор и выбранное сопровождение "
            "оплачиваются вместе в одном счёте.",
        ),
        (
            "en",
            "Creator selection and chosen management "
            "are paid together in one invoice.",
        ),
        ("kk", "Іріктеу мен таңдалған сүйемелдеу бір шотпен бірге төленеді."),
        (
            "be",
            "Падбор і выбранае суправаджэнне "
            "аплачваюцца разам у адным рахунку.",
        ),
        ("uz", "Tanlov va tanlangan hamrohlik bitta hisobda birga to‘lanadi."),
    ],
)
def test_accompaniment_payment_terms_are_shown_before_checkout(
    page, platform, locale, disclosure
):
    open_app(page, SelectionNetwork(locale), platform, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    fill(page, manager=True)
    expect(page.locator("#intake-preview .umc-receipt-total")).to_be_visible()
    page.locator("#btn-intake-create").click()
    expect(page.locator("#intake-result")).to_contain_text(disclosure)


@pytest.mark.parametrize("platform", ["telegram", "max"])
def test_platform_checkboxes_align_with_clickable_labels_on_mobile(
    page, platform
):
    page.set_viewport_size({"width": 320, "height": 740})
    open_app(page, SelectionNetwork(), platform, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    page.evaluate(
        "() => { window.__host.wa.colorScheme = 'dark'; "
        "window.__host.events.themeChanged(); }"
    )

    platforms = page.get_by_role("group", name="Площадки (хотя бы одна)")
    expect(platforms.get_by_role("checkbox")).to_have_count(5)
    for row in platforms.locator("label").all():
        checkbox = row.get_by_role("checkbox")
        text = row.locator("span")
        checkbox_box = checkbox.bounding_box()
        text_box = text.bounding_box()
        row_box = row.bounding_box()
        assert (
            checkbox_box is not None
            and text_box is not None
            and row_box is not None
        )
        assert checkbox_box["x"] + checkbox_box["width"] < text_box["x"]
        assert checkbox_box["y"] + checkbox_box["height"] / 2 == pytest.approx(
            text_box["y"] + text_box["height"] / 2, abs=1
        )
        assert row_box["height"] >= 44
        text.click()
        expect(checkbox).to_be_checked()


@pytest.mark.parametrize("platform", ["telegram", "max"])
@pytest.mark.parametrize("locale", ["ru", "en", "kk", "be", "uz"])
def test_actual_intake_uses_server_policy_and_persisted_quote(
    page, platform, locale
):
    network = SelectionNetwork(locale)
    errors = open_app(page, network, platform, init_data=SIGNED)
    expect(page.locator("#btn-show-create-order")).to_be_visible()
    page.locator("#btn-show-create-order").click()
    expect(page.locator("#screen-intake")).to_be_visible()
    fill(page, manager=True)
    page.locator("#intake-area").check()
    page.locator("#intake-city").fill("Омск, Томск")
    expect(page.locator("#intake-city-hint")).to_contain_text(
        {
            "ru": "города",
            "en": "cities",
            "kk": "Қалаларды",
            "be": "гарады",
            "uz": "Shahar",
        }[locale]
    )
    for field in ("age", "followers"):
        page.locator("#intake-min_" + field).fill("25")
        upper = page.locator("#intake-max_" + field)
        upper.fill("24")
        assert upper.evaluate("el => el.validity.rangeUnderflow")
        upper.fill("25")
        assert upper.evaluate("el => el.validity.valid")
    expect(page.locator("#btn-intake-create")).to_contain_text(
        {
            "ru": "Оплатить",
            "en": "Pay",
            "kk": "Төлеу",
            "be": "Аплаціць",
            "uz": "To‘lash",
        }[locale]
    )
    page.locator("#btn-intake-create").click()
    expect(page.locator("#intake-result")).to_be_visible()
    expect(page.locator("#btn-intake-new")).to_have_text(
        {
            "ru": "Создать ещё один заказ",
            "en": "Create another order",
            "kk": "Тағы бір тапсырыс жасау",
            "be": "Стварыць яшчэ адзін заказ",
            "uz": "Yana buyurtma yaratish",
        }[locale]
    )
    expect(page.locator("#intake-total")).to_have_attribute(
        "data-minor", "5100000"
    )
    assert (
        page.locator(
            '#intake-components [data-position-total="170000"]'
        ).count()
        == 30
    )
    assert len(network.creates) == 1
    sent = network.creates[0]
    assert sent["init_data"] == SIGNED and sent["platform"] == platform
    assert sent["targeting"]["geography"] == "Омск, Томск"
    assert "city" not in sent["targeting"]
    assert sent["targeting"]["max_age"] == sent["targeting"]["min_age"] == 25
    assert sent["policy_version"] == POLICY
    assert sent.get("accompaniment_ordinals") is None
    assert sent["honorarium"] == "999.00"
    assert (
        not {
            "client_id",
            "order_id",
            "manager_id",
            "approved_at",
            "amount_minor",
        }
        & sent.keys()
    )
    assert page.locator('#screen-intake [href*="pay"]').count() == 0
    assert errors == []


def test_uncertain_create_keeps_same_payload_and_key_until_explicit_retry(page):
    network = SelectionNetwork()
    network.abort = True
    open_app(page, network, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    fill(page)
    page.locator("#btn-intake-create").click()
    expect(page.locator("#btn-intake-retry")).to_be_visible()
    expect(page.locator("#btn-intake-new")).to_be_hidden()
    assert len(network.creates) == 1
    page.reload()
    page.locator("#btn-show-create-order").click()
    expect(page.locator("#btn-intake-retry")).to_be_visible()
    expect(page.locator("#btn-intake-new")).to_be_hidden()
    assert len(network.creates) == 1
    network.abort = False
    page.locator("#btn-intake-retry").click()
    expect(page.locator("#intake-result")).to_be_visible()
    assert network.creates[0] == network.creates[1]


@pytest.mark.parametrize("platform", ["telegram", "max"])
def test_uncertain_create_survives_closing_and_reopening_webview(
    page, platform
):
    network = SelectionNetwork()
    network.abort = True
    open_app(page, network, platform, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    fill(page)
    page.locator("#btn-intake-create").click()
    expect(page.locator("#btn-intake-retry")).to_be_visible()
    original = network.creates[0]
    context = page.context
    page.close()

    reopened = context.new_page()
    try:
        open_app(reopened, network, platform, init_data=SIGNED)
        reopened.locator("#btn-show-create-order").click()
        expect(reopened.locator("#btn-intake-retry")).to_be_visible()
        network.abort = False
        reopened.locator("#btn-intake-retry").click()
        expect(reopened.locator("#intake-result")).to_be_visible()
        assert len(network.creates) == 2
        assert network.creates[1] == original
    finally:
        reopened.close()


@pytest.mark.parametrize("platform", ["telegram", "max"])
def test_existing_session_pending_request_is_migrated_before_webview_closes(
    page, platform
):
    network = SelectionNetwork()
    open_app(page, network, platform, init_data=SIGNED)
    legacy = {
        "operation_key": "miniapp:intake:legacy-synthetic-key",
        "policy_version": POLICY,
        "product_link": "https://example.test/legacy",
        "offer_text": "Original legacy request",
        "honorarium": "999.00",
        "selection_due_at": "2030-01-01T12:00:00.000Z",
        "contact_reference": "@legacy_client",
        "service_mode": "self_service",
        "accompaniment_ordinals": [],
        "position_count": 30,
        "order_type": "ugc_only",
    }
    page.evaluate(
        "data => sessionStorage.setItem("
        "data.key, JSON.stringify(data.payload))",
        {"key": f"umc:intake:{platform}:{CLIENT}", "payload": legacy},
    )
    page.locator("#btn-show-create-order").click()
    expect(page.locator("#btn-intake-retry")).to_be_visible()
    context = page.context
    page.close()
    reopened = context.new_page()
    try:
        open_app(reopened, network, platform, init_data=SIGNED)
        reopened.locator("#btn-show-create-order").click()
        expect(reopened.locator("#btn-intake-retry")).to_be_visible()
        reopened.locator("#btn-intake-retry").click()
        expect(reopened.locator("#intake-result")).to_be_visible()
        assert len(network.creates) == 1
        assert all(
            network.creates[0][key] == value for key, value in legacy.items()
        )
    finally:
        reopened.close()


@pytest.mark.parametrize("platform", ["telegram", "max"])
def test_closing_after_server_success_preserves_safe_retry(page, platform):
    network = SelectionNetwork()
    open_app(page, network, platform, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    fill(page)
    page.evaluate("""() => {
      UMCIntakeProgress.complete = () => new Promise(() => {
        window.cleanupWaiting = true;
      });
    }""")
    page.locator("#btn-intake-create").click()
    page.wait_for_function("window.cleanupWaiting === true")
    original = network.creates[0]
    context = page.context
    page.close()
    reopened = context.new_page()
    try:
        open_app(reopened, network, platform, init_data=SIGNED)
        reopened.locator("#btn-show-create-order").click()
        expect(reopened.locator("#btn-intake-retry")).to_be_visible()
        assert network.creates == [original]
        reopened.locator("#btn-intake-retry").click()
        expect(reopened.locator("#intake-result")).to_be_visible()
        assert network.creates == [original, original]
    finally:
        reopened.close()


@pytest.mark.parametrize("platform", ["telegram", "max"])
@pytest.mark.parametrize("reload", [False, True])
def test_lost_indexeddb_recovers_same_pending_request(page, platform, reload):
    network = SelectionNetwork()
    network.abort = True
    open_app(page, network, platform, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    fill(page)
    page.locator("#btn-intake-create").click()
    expect(page.locator("#btn-intake-retry")).to_be_visible()
    original = network.creates[0]
    reset_intake_storage(page)
    if reload:
        page.reload()
        page.locator("#btn-show-create-order").click()
        expect(page.locator("#btn-intake-retry")).to_be_visible()
    network.abort = False
    page.locator("#btn-intake-retry").click()
    expect(page.locator("#intake-result")).to_be_visible()
    assert network.creates == [original, original]


@pytest.mark.parametrize("platform", ["telegram", "max"])
def test_new_order_waits_for_confirmed_draft_cleanup(page, platform):
    network = SelectionNetwork()
    open_app(page, network, platform, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    fill(page)
    page.evaluate("""() => {
      window.originalRemoveItem = Storage.prototype.removeItem;
      Storage.prototype.removeItem = function(key) {
        if (this === localStorage && key.startsWith('umc:intake-draft:'))
          throw new Error('synthetic cleanup failure');
        return window.originalRemoveItem.call(this, key);
      };
    }""")
    page.locator("#btn-intake-create").click()
    expect(page.locator("#intake-result")).to_be_visible()
    page.locator("#btn-intake-new").click()
    expect(page.locator("#intake-error")).not_to_be_empty()
    expect(page.locator("#intake-result")).to_be_visible()
    expect(page.locator("#form-umc-intake")).to_be_hidden()
    assert len(network.creates) == 1
    page.evaluate("""() => {
      Storage.prototype.removeItem = window.originalRemoveItem;
    }""")
    page.locator("#btn-intake-new").click()
    expect(page.locator("#form-umc-intake")).to_be_visible()
    expect(page.locator("#intake-brief")).to_have_value("")


@pytest.mark.parametrize("platform", ["telegram", "max"])
def test_stale_window_cannot_resubmit_a_completed_draft(page, platform):
    network = SelectionNetwork()
    open_app(page, network, platform, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    fill(page)
    other = page.context.new_page()
    try:
        open_app(other, network, platform, init_data=SIGNED)
        other.locator("#btn-show-create-order").click()
        expect(other.locator("#intake-brief")).to_have_value(
            page.locator("#intake-brief").input_value()
        )
        expect(other.locator("#btn-intake-create")).to_be_visible()
        original_brief = page.locator("#intake-brief").input_value()
        page.locator("#btn-intake-create").click()
        expect(page.locator("#intake-result")).to_be_visible()
        page.locator("#btn-intake-new").click()
        expect(page.locator("#form-umc-intake")).to_be_visible()
        other.locator("#btn-intake-create").click()
        expect(other.locator("#intake-error")).not_to_be_empty()
        assert len(network.creates) == 1
        other.locator("#btn-intake-fresh").click()
        expect(other.locator("#intake-brief")).to_have_value(original_brief)
        other.locator("#intake-brief").fill("Intentionally new order")
        other.locator("#btn-intake-create").click()
        expect(other.locator("#intake-result")).to_be_visible()
        assert len(network.creates) == 2
        assert network.creates[1]["offer_text"] == "Intentionally new order"
    finally:
        other.close()


@pytest.mark.parametrize("platform", ["telegram", "max"])
def test_other_window_does_not_resurrect_rejected_request(page, platform):
    network = SelectionNetwork()
    network.hold = True
    open_app(page, network, platform, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    fill(page)
    other = page.context.new_page()
    try:
        open_app(other, network, platform, init_data=SIGNED)
        other.locator("#btn-show-create-order").click()
        fill(other)
        page.locator("#btn-intake-create").click()
        expect(page.locator("#screen-intake")).to_have_attribute(
            "aria-busy", "true"
        )
        other.locator("#btn-intake-create").click()
        expect(other.locator("#btn-intake-retry")).to_be_visible()
        route, _ = network.pending.pop()
        route.fulfill(status=422, json={"detail": "synthetic invalid"})
        expect(page.locator("#form-umc-intake")).to_be_visible()
        expect(page.locator("#intake-error")).not_to_be_empty()
        other.reload()
        other.locator("#btn-show-create-order").click()
        expect(other.locator("#form-umc-intake")).to_be_visible()
        network.hold = False
        page.locator("#intake-brief").fill("Corrected request")
        page.locator("#btn-intake-create").click()
        expect(page.locator("#intake-result")).to_be_visible()
        assert len(network.creates) == 2
        assert network.creates[1]["offer_text"] == "Corrected request"
    finally:
        for route, payload in network.pending:
            route.fulfill(json=network.created(payload))
        other.close()


@pytest.mark.parametrize("platform", ["telegram", "max"])
def test_first_rejection_cannot_clear_a_concurrent_retry(page, platform):
    network = SelectionNetwork()
    network.hold = True
    open_app(page, network, platform, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    fill(page)
    other = page.context.new_page()
    try:
        open_app(other, network, platform, init_data=SIGNED)
        other.locator("#btn-show-create-order").click()
        fill(other)
        page.locator("#btn-intake-create").click()
        expect(page.locator("#screen-intake")).to_have_attribute(
            "aria-busy", "true"
        )
        other.locator("#btn-intake-create").click()
        expect(other.locator("#btn-intake-retry")).to_be_visible()
        other.locator("#btn-intake-retry").click()
        expect(other.locator("#screen-intake")).to_have_attribute(
            "aria-busy", "true"
        )
        for _ in range(100):
            if len(network.pending) == 2:
                break
            other.wait_for_timeout(25)
        assert len(network.pending) == 2
        first, second = network.pending[:]
        network.pending.clear()
        first[0].fulfill(status=422, json={"detail": "synthetic invalid"})
        expect(page.locator("#btn-intake-retry")).to_be_visible()
        second[0].fulfill(json=network.created(second[1]))
        expect(other.locator("#intake-result")).to_be_visible()
        assert len(network.creates) == 2
        assert network.creates[0] == network.creates[1]
    finally:
        for route, payload in network.pending:
            route.fulfill(json=network.created(payload))
        other.close()


@pytest.mark.parametrize("platform", ["telegram", "max"])
def test_other_open_window_cannot_replace_unknown_order_request(page, platform):
    network = SelectionNetwork()
    network.abort = True
    open_app(page, network, platform, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    fill(page)
    other = page.context.new_page()
    try:
        open_app(other, network, platform, init_data=SIGNED)
        other.locator("#btn-show-create-order").click()
        fill(other)
        other.locator("#intake-brief").fill(
            "Different order from another window"
        )
        page.locator("#btn-intake-create").click()
        expect(page.locator("#btn-intake-retry")).to_be_visible()
        original = network.creates[0]
        other.locator("#btn-intake-create").click()
        expect(other.locator("#btn-intake-retry")).to_be_visible()
        assert network.creates == [original]
        network.abort = False
        other.locator("#btn-intake-retry").click()
        expect(other.locator("#intake-result")).to_be_visible()
        assert network.creates == [original, original]
    finally:
        other.close()


@pytest.mark.parametrize("platform", ["telegram", "max"])
def test_unavailable_durable_storage_blocks_unrecoverable_create(
    page, platform
):
    network = SelectionNetwork()
    open_app(page, network, platform, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    fill(page)
    page.evaluate("Object.defineProperty(window, 'indexedDB', {value: null})")
    page.locator("#btn-intake-create").click()
    expect(page.locator("#intake-error")).not_to_be_empty()
    assert network.creates == []


@pytest.mark.parametrize("platform", ["telegram", "max"])
def test_checkout_returns_to_saved_order_after_viewing_selection(
    page, platform
):
    network = SelectionNetwork()
    open_app(page, network, platform, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    fill(page)
    page.locator("#btn-intake-create").click()
    expect(page.locator("#intake-result #umc-checkout")).to_be_visible()
    page.locator("#btn-intake-selection").click()
    expect(page.locator("#screen-selection #umc-checkout")).to_be_visible()
    page.locator("#btn-selection-back").click()
    expect(page.locator("#intake-result #umc-checkout")).to_be_visible()
    expect(
        page.locator("#intake-result #umc-checkout-status")
    ).to_have_attribute("data-state", "not_requested")
    assert any(
        path.endswith(f"/financial/orders/{ORDER}/checkout-status")
        for path, _ in network.requests
    )


@pytest.mark.parametrize("platform", ["telegram", "max"])
def test_completed_receipt_allows_explicit_new_order_with_fresh_key(
    page, platform
):
    network = SelectionNetwork("en")
    errors = open_app(page, network, platform, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    fill(page, manager=True)
    page.locator("#btn-intake-create").click()
    expect(page.locator("#intake-result")).to_be_visible()
    expect(page.locator("#btn-intake-new")).to_have_text("Create another order")
    page.locator("#btn-intake-new").click()
    expect(page.locator("#form-umc-intake")).to_be_visible()
    expect(page.locator("#intake-result")).to_be_hidden()
    expect(page.locator("#intake-product")).to_have_value("")
    expect(page.locator("#intake-brief")).to_have_value("")
    expect(page.locator("#intake-policy")).to_have_value(POLICY)
    expect(
        page.locator('input[name="intake-mode"][value="self_service"]')
    ).to_be_checked()
    expect(page.locator("#intake-position-options")).to_have_count(0)
    assert page.evaluate("sessionStorage.length") == 0
    assert len(network.creates) == 1
    fill(page)
    page.locator("#btn-intake-create").click()
    expect(page.locator("#intake-result")).to_be_visible()
    assert len(network.creates) == 2
    assert (
        network.creates[0]["operation_key"]
        != network.creates[1]["operation_key"]
    )
    assert network.creates[1]["service_mode"] == "self_service"
    assert network.creates[1].get("accompaniment_ordinals") is None
    assert errors == []


def test_completed_receipt_reset_requires_safe_pending_storage_cleanup(page):
    network = SelectionNetwork("en")
    open_app(page, network, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    fill(page)
    page.locator("#btn-intake-create").click()
    expect(page.locator("#intake-result")).to_be_visible()
    page.evaluate(
        "payload => sessionStorage.setItem("
        "'umc:intake:telegram:' + payload.client, "
        "JSON.stringify(payload.request))",
        {"client": CLIENT, "request": network.creates[0]},
    )
    page.evaluate("""() => {
        window.syntheticRemoveItem = Storage.prototype.removeItem;
        Storage.prototype.removeItem = () => {
            throw new Error('synthetic storage failure');
        };
    }""")
    page.locator("#btn-intake-new").click()
    expect(page.locator("#intake-error")).to_contain_text("safe retry")
    expect(page.locator("#intake-result")).to_be_visible()
    expect(page.locator("#form-umc-intake")).to_be_hidden()
    assert page.evaluate("sessionStorage.length") == 1
    assert len(network.creates) == 1
    page.evaluate(
        "() => { Storage.prototype.removeItem = window.syntheticRemoveItem; }"
    )
    page.locator("#btn-intake-new").click()
    expect(page.locator("#form-umc-intake")).to_be_visible()
    assert page.evaluate("sessionStorage.length") == 0
    assert len(network.creates) == 1


def test_rejected_retry_cannot_discard_previously_unknown_original_request(
    page,
):
    network = SelectionNetwork()
    network.abort = True
    open_app(page, network, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    fill(page)
    page.locator("#btn-intake-create").click()
    expect(page.locator("#btn-intake-retry")).to_be_visible()
    network.abort = False
    network.create_code = 422
    page.locator("#btn-intake-retry").click()
    expect(page.locator("#intake-error")).not_to_be_empty()
    expect(page.locator("#screen-intake")).to_have_attribute(
        "aria-busy", "false"
    )
    expect(page.locator("#btn-intake-retry")).to_be_visible()
    expect(page.locator("#form-umc-intake")).to_be_hidden()
    network.create_code = 200
    page.locator("#btn-intake-retry").click()
    expect(page.locator("#intake-result")).to_be_visible()
    assert network.creates[0] == network.creates[1] == network.creates[2]


@pytest.mark.parametrize("locale", ["ru", "en", "kk", "be", "uz"])
def test_paused_intake_is_localized_readable_at_320px(page, locale):
    page.set_viewport_size({"width": 320, "height": 720})
    network = SelectionNetwork(locale, paused=True)
    errors = open_app(page, network, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    expect(page.locator("#intake-paused")).to_be_visible()
    expect(page.locator("#form-umc-intake")).to_be_hidden()
    assert network.creates == []
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth"
    )
    screenshot(page, f"intake-{locale}-paused-320")
    assert errors == []


def test_changed_credentials_cannot_refresh_previous_accounts_selection(page):
    network = SelectionNetwork()
    open_app(page, network, init_data=SIGNED, query=f"?selection={ORDER}")
    expect(page.locator('[data-position="1"]')).to_be_visible()
    original_reads = [
        body for path, body in network.requests if path.endswith("/selection")
    ]
    auth_b = generate_init_data("test-token", 102, "synthetic_second_owner")
    page.evaluate("auth => {window.__host.wa.initData=auth;}", auth_b)
    page.locator("#btn-selection-refresh").click()
    expect(page.locator("#selection-error")).not_to_be_empty()
    expect(page.locator("#screen-selection")).to_have_attribute(
        "aria-busy", "false"
    )
    assert [
        body for path, body in network.requests if path.endswith("/selection")
    ] == original_reads
    expect(page.locator("[data-position]")).to_have_count(0)


def test_selection_replacement_never_claims_new_creator_delivered(page):
    network = SelectionNetwork(paused=True)
    errors = open_app(
        page, network, init_data=SIGNED, query=f"?selection={ORDER}"
    )
    expect(page.locator("#screen-selection")).to_be_visible()
    expect(
        page.locator('[data-position="1"] [data-current-delivery]')
    ).to_have_attribute("data-state", "unknown")
    expect(
        page.locator('[data-position="1"] [data-delivery-history]')
    ).to_contain_text("previous_actual_synthetic")
    expect(page.locator("#selection-paused")).to_be_visible()
    assert [
        body for path, body in network.requests if path.endswith("/selection")
    ][-1] == {
        "init_data": SIGNED,
        "platform": "telegram",
    }
    assert (
        page.locator("#screen-selection [data-provider-command]").count() == 0
    )
    assert errors == []


def test_accepted_projection_without_current_immutable_receipt_stays_unknown(
    page,
):
    network = SelectionNetwork()
    network.positions[0]["delivery_state"] = "accepted"
    open_app(page, network, init_data=SIGNED, query=f"?selection={ORDER}")
    expect(page.locator("#screen-selection")).to_be_visible()
    expect(
        page.locator('[data-position="1"] [data-current-delivery]')
    ).to_have_attribute("data-state", "unknown")


def test_manual_contact_points_to_telegram_card(page):
    network = SelectionNetwork()
    network.positions[0]["delivery_state"] = "card_ready"
    open_app(page, network, init_data=SIGNED, query=f"?selection={ORDER}")
    current = page.locator('[data-position="1"] [data-current-delivery]')
    expect(current).to_have_attribute("data-state", "card_ready")
    expect(current).to_contain_text(
        "Контакт доступен в итогах заказа в Telegram"
    )


def test_v1_list_links_to_actual_selection_without_legacy_pay_control(page):
    network = SelectionNetwork()
    network.order = {
        "order_id": ORDER,
        "status": "new",
        "product_link": "https://example.test/product",
        "price": 999,
        "currency_symbol": "₽",
        "created_at": "2026-10-23T10:00:00Z",
        "financial_version": POLICY,
        "payment_link": "https://t.me/synthetic?start=pay_fake",
    }
    open_app(page, network, init_data=SIGNED)
    page.locator("#btn-show-orders-list").click()
    expect(page.locator("#screen-customer-orders article")).to_be_visible()
    assert page.locator('#orders-list a[href*="pay_"]').count() == 0
    page.locator("#screen-customer-orders article button").first.click()
    expect(page.locator("#screen-selection")).to_be_visible()


def test_pending_native_action_cannot_double_send_and_back_is_real(page):
    network = SelectionNetwork()
    network.hold = True
    try:
        open_app(page, network, native=True, init_data=SIGNED)
        page.wait_for_function("window.__host.wa.MainButton.visible")
        page.evaluate("window.__host.wa.MainButton.click()")
        fill(page)
        page.wait_for_function(
            "window.__host.wa.MainButton.visible && "
            "window.__host.wa.MainButton.params.is_active"
        )
        page.evaluate("window.__host.wa.MainButton.click()")
        expect(page.locator("#screen-intake")).to_have_attribute(
            "aria-busy", "true"
        )
        page.evaluate("window.__host.wa.MainButton.click()")
        expect(page.locator("#intake-result")).to_be_hidden()
        assert len(network.creates) == len(network.pending) == 1
        route, payload = network.pending.pop()
        route.fulfill(json=network.created(payload))
        expect(page.locator("#intake-result")).to_be_visible()
        page.evaluate("window.__host.wa.BackButton.click()")
        expect(page.locator("#screen-advertiser-dashboard")).to_be_visible()
    finally:
        for route, payload in network.pending:
            route.fulfill(json=network.created(payload))


def test_no_eligible_policy_never_shows_action_or_guesses_a_version(page):
    network = SelectionNetwork()
    network.policies = []
    open_app(page, network, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    expect(page.locator("#intake-empty")).to_be_visible()
    expect(page.locator("#form-umc-intake")).to_be_hidden()
    assert network.creates == []


def test_opaque_published_terms_reference_remains_visible_literal_text(page):
    network = SelectionNetwork()
    reference = "actual-published-reference:<b>terms</b>"
    network.policies[0]["terms_reference"] = reference
    open_app(page, network, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    page.locator("#intake-policy").select_option(POLICY)
    expect(page.locator("#intake-terms")).to_contain_text(reference)
    assert page.locator("#intake-terms b").count() == 0


@pytest.mark.parametrize("status", [403, 404, 503])
def test_unavailable_selection_clears_previously_visible_private_facts(
    page, status
):
    network = SelectionNetwork()
    open_app(page, network, init_data=SIGNED, query=f"?selection={ORDER}")
    expect(page.locator('[data-position="1"]')).to_be_visible()
    network.selection_code = status
    page.locator("#btn-selection-refresh").click()
    expect(page.locator("#selection-error")).not_to_be_empty()
    assert page.locator("[data-position]").count() == 0
    if status == 503:
        expect(page.locator("#selection-error")).to_contain_text(
            "Не удалось загрузить данные"
        )


@pytest.mark.parametrize(
    "query",
    [
        "?selection=invalid",
        f"?selection={ORDER}&selection={ORDER}",
        "?selection=00000000-0000-0000-0000-000000000000",
    ],
)
def test_invalid_selection_context_never_fetches_private_order(page, query):
    network = SelectionNetwork()
    open_app(page, network, init_data=SIGNED, query=query)
    expect(page.locator("#selection-error")).not_to_be_empty()
    assert not [
        path for path, _ in network.requests if path.endswith("/selection")
    ]


def test_source_text_is_safe_and_current_acceptance_needs_matching_fact(page):
    network = SelectionNetwork()
    position = network.positions[0]
    position["delivery_state"] = "accepted"
    position["delivered_at"] = "2026-10-23T11:00:00Z"
    position["instagram_url"] = "javascript:window.injected=true"
    position["deliveries"].append(
        {
            "assignment_id": position["assignment_id"],
            "creator_id": position["creator_id"],
            "instagram_url": "<img src=x onerror=window.injected=true>",
            "accepted_at": position["delivered_at"],
            "current": True,
        }
    )
    errors = open_app(
        page, network, init_data=SIGNED, query=f"?selection={ORDER}"
    )
    expect(page.locator("[data-current-delivery]")).to_have_attribute(
        "data-state", "accepted"
    )
    expect(page.locator("[data-delivery-history]")).to_contain_text(
        "<img src=x"
    )
    assert page.locator("#screen-selection img").count() == 0
    assert page.locator('#screen-selection a[href^="javascript:"]').count() == 0
    assert page.evaluate("window.injected === undefined")
    assert errors == []


@pytest.mark.parametrize("platform,locale", [("telegram", "ru"), ("max", "kk")])
def test_dark_form_quote_and_selection_fit_320px(page, platform, locale):
    page.set_viewport_size({"width": 320, "height": 720})
    network = SelectionNetwork(locale)
    errors = open_app(page, network, platform, init_data=SIGNED)
    page.evaluate(
        "window.__host.wa.colorScheme='dark'; "
        "window.__host.events.themeChanged()"
    )
    page.locator("#btn-show-create-order").click()
    fill(page, manager=True)
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    expect(page.locator("#intake-terms")).to_be_visible()
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth"
    )
    screenshot(page, f"intake-{platform}-{locale}-form-dark-320")
    page.locator("#btn-intake-create").click()
    expect(page.locator("#intake-total")).to_have_attribute(
        "data-minor", "5100000"
    )
    expect(page.locator("#intake-lead-state")).to_have_attribute(
        "data-state", "requested_unpaid"
    )
    screenshot(page, f"intake-{platform}-{locale}-saved-dark-320")
    page.locator("#btn-intake-selection").click()
    expect(page.locator("[data-current-delivery]")).to_have_attribute(
        "data-state", "unknown"
    )
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth"
    )
    screenshot(page, f"selection-{platform}-{locale}-history-dark-320")
    assert errors == []


def test_light_320px_count_and_full_accompaniment_quote(page):
    page.set_viewport_size({"width": 320, "height": 720})
    network = SelectionNetwork("en")
    errors = open_app(page, network, init_data=SIGNED)
    page.locator("#btn-show-create-order").click()
    fill(page, manager=True)
    page.locator("#intake-count-preset").focus()
    expect(page.locator("#intake-count-preset")).to_have_value("30")
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth"
    )
    screenshot(page, "intake-en-subset-light-320")
    page.locator("#btn-intake-create").click()
    expect(page.locator("#intake-total")).to_have_attribute(
        "data-minor", "5100000"
    )
    screenshot(page, "intake-en-subset-saved-light-320")
    assert errors == []


@pytest.mark.parametrize("platform", ["telegram", "max"])
def test_order_work_results_use_the_same_saved_row_from_the_customer_prompt(
    page,
    platform,
):
    creator = str(UUID(int=51))

    class WorkNetwork(SelectionNetwork):
        def __init__(self):
            super().__init__()
            self.answer_calls = []

        def route(self, route):
            path = urlparse(route.request.url).path
            if path == "/miniapp/api/me":
                route.fulfill(
                    json={
                        "user_id": CLIENT,
                        "locale": "ru",
                        "country": "ru",
                        "work_results_enabled": True,
                        "has_advertiser_profile": True,
                        "advertiser_profile": {"agreement_confirmed": True},
                    }
                )
            elif path.endswith("/work-results/list"):
                assert route.request.post_data_json["order_id"] == ORDER
                route.fulfill(json=[self.row()])
            elif path.endswith(f"/work-results/{ORDER}/{creator}/contact"):
                assert "answer" not in route.request.post_data_json
                route.fulfill(json={"message": "Отметка сохранена"})
            elif path.endswith(f"/work-results/{ORDER}/{creator}/answer"):
                self.answer_calls.append(route.request.post_data_json["answer"])
                route.fulfill(json=self.row())
            else:
                super().route(route)

        def row(self):
            return {
                "order_id": ORDER,
                "creator_id": creator,
                "role": "client",
                "creator_name": "Анна",
                "creator_telegram": "@anna_test",
                "title": "Восстанавливающий шампунь",
                "url": "https://example.test/clip",
                "state": "worked" if self.answer_calls else "confirming",
                "answer": "worked" if self.answer_calls else None,
            }

    network = WorkNetwork()
    signed = (
        SIGNED
        if platform == "telegram"
        else SIGNED + "&start_param=work-" + UUID(ORDER).hex
    )
    errors = open_app(
        page,
        network,
        platform,
        init_data=signed,
        query=f"?work_order={ORDER}" if platform == "telegram" else "",
    )
    card = page.locator("#screen-publication-results")
    expect(
        card.get_by_role("heading", name="Восстанавливающий шампунь")
    ).to_be_visible()
    expect(
        card.get_by_role("heading", name="Анна @anna_test", exact=True)
    ).to_be_visible()
    expect(card.get_by_role("link", name="Открыть материал")).to_have_attribute(
        "href", "https://example.test/clip"
    )
    card.get_by_role("button", name="Не отвечает", exact=True).click()
    card.get_by_role("button", name="Сообщить о проблеме").click()
    expect(card.get_by_text("Отметка сохранена")).to_be_visible()
    assert not network.answer_calls
    card.get_by_role("button", name="Принять работу", exact=True).click()
    card.get_by_role("button", name="Принять работу", exact=True).last.click()
    expect(card.get_by_role("button", name="5", exact=True)).to_be_visible()
    expect(
        card.get_by_role("heading", name="Анна @anna_test", exact=True)
    ).to_be_visible()
    assert network.answer_calls == ["worked"]
    assert not errors


class ResultsNetwork(SelectionNetwork):
    def __init__(self, role):
        super().__init__()
        self.role = role
        self.answers = []
        self.failure = False

    def route(self, route):
        path = urlparse(route.request.url).path
        if path == "/miniapp/api/me":
            creator = self.role == "creator"
            return route.fulfill(
                json={
                    "user_id": CLIENT,
                    "locale": "ru",
                    "country": "ru",
                    "work_results_enabled": True,
                    "has_blogger_profile": creator,
                    "has_advertiser_profile": not creator,
                    "blogger_profile": {
                        "confirmed": True,
                        "agreement_confirmed": True,
                    }
                    if creator
                    else None,
                    "advertiser_profile": None
                    if creator
                    else {"agreement_confirmed": True},
                }
            )
        if path.endswith("/social/accounts"):
            return route.fulfill(
                json={
                    "accounts": [],
                    "next_platform": "instagram",
                    "show_prompt": False,
                }
            )
        row = dict(
            order_id=ORDER,
            creator_id=CLIENT,
            role=self.role,
            title="Обзор заведения в Москве",
            creator_name="Тест",
            state="waiting",
            answer=None,
            url=None,
        )
        if path.endswith("/work-results/list"):
            if self.failure:
                return route.fulfill(status=503, json={"detail": "unavailable"})
            return route.fulfill(json=[row])
        if path.endswith("/orders/creator/get"):
            assert route.request.post_data_json["order_id"] == ORDER
            return route.fulfill(
                json={
                    "title": row["title"],
                    "summary": "Задача. " * 120,
                    "brief": "Тестовое задание",
                    "contact": "https://t.me/test_client",
                    "contact_label": "Написать заказчику",
                    "support": "https://t.me/test_support",
                }
            )
        if path.endswith("/answer"):
            self.answers.append(route.request.post_data_json)
            if self.failure:
                return route.fulfill(
                    status=409, json={"detail": "order_work_result_not_saved"}
                )
            return route.fulfill(
                json=row
                | {
                    "state": "worked",
                    "answer": "worked",
                    "url": self.answers[-1]["url"],
                }
            )
        return super().route(route)


@pytest.mark.parametrize("platform", ["telegram", "max"])
@pytest.mark.parametrize("role", ["creator", "client"])
@pytest.mark.parametrize("width,height", [(320, 568), (390, 844), (844, 390)])
def test_results_fit_initial_viewport_even_in_older_hosts(
    page, platform, role, width, height
):
    page.set_viewport_size({"width": width, "height": height})
    page.add_init_script(
        "delete String.prototype.replaceAll; "
        "delete Element.prototype.replaceChildren;"
    )
    network = ResultsNetwork(role)
    errors = open_app(page, network, platform, native=True, init_data=SIGNED)
    page.evaluate(
        """h => { window.__host.wa.viewportStableHeight=h;
        window.dispatchEvent(new Event('resize')); }""",
        height,
    )
    entry = page.locator(
        "#btn-publication-work"
        if role == "creator"
        else "#btn-publication-review"
    )
    entry.click()
    card = page.locator("#publication-results-list")
    expect(card.locator("h2")).to_be_in_viewport()
    expect(page.locator("#publication-results-title")).to_be_in_viewport()
    assert page.evaluate(
        "window.scrollY === 0 && document.body.scrollWidth <= innerWidth"
    )
    details = card.get_by_role("button", name="Заказ и контакты")
    if role == "creator":
        expect(details).to_be_in_viewport(ratio=1)
        details.click()
        contact = card.get_by_role("link", name="Написать заказчику")
        expect(contact).to_be_in_viewport()
        contact.click()
        assert page.evaluate("window.__host.calls.slice(-1)[0]") == [
            "telegram-link" if platform == "telegram" else "link",
            "https://t.me/test_client",
        ]
    else:
        expect(details).to_have_count(0)
    page.evaluate("window.__host.wa.BackButton.click()")
    expect(entry).to_be_visible()
    assert not errors


@pytest.mark.parametrize("platform", ["telegram", "max"])
def test_work_link_recovers_without_losing_input_or_sending_twice(
    page, platform
):
    network = ResultsNetwork("creator")
    network.failure = True
    page.add_init_script(
        "delete String.prototype.replaceAll; "
        "delete Element.prototype.replaceChildren;"
    )
    errors = open_app(
        page,
        network,
        platform,
        init_data=SIGNED,
        query=f"?work_order={ORDER}&work_action=link",
    )
    retry = page.get_by_role("button", name="Повторить загрузку")
    expect(retry).to_be_in_viewport()
    network.failure = False
    retry.click()
    card = page.locator("#publication-results-list")
    field = card.get_by_label("Ссылка на готовую работу")
    expect(field).to_be_in_viewport()
    field.fill("http://example.test/work")
    save = card.get_by_role("button", name="Сохранить ссылку")
    save.click()
    expect(
        card.get_by_text("Укажите полную ссылку", exact=False)
    ).to_be_visible()
    assert not network.answers
    url = "https://example.test/work"
    field.fill(url)
    network.failure = True
    save.click()
    expect(
        card.get_by_text("Результат не сохранён", exact=False)
    ).to_be_in_viewport()
    expect(field).to_have_value(url)
    assert len(network.answers) == 1
    network.failure = False
    save.click()
    expect(card.get_by_role("link", name="Открыть материал")).to_have_attribute(
        "href", url
    )
    assert len(network.answers) == 2
    assert not errors
