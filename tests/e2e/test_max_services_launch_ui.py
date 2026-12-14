"""MAX launch payload must open the requested services screen."""

import pytest
from playwright.sync_api import expect

from tests.e2e.test_customer_workflows_ui import FullServiceCatalogNetwork
from tests.e2e.test_miniapp_design_system import open_app
from tests.e2e.test_miniapp_selection_ui import SIGNED

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(30)]


def test_max_launch_payload_opens_services(page):
    errors = open_app(
        page,
        FullServiceCatalogNetwork(),
        "max",
        init_data=SIGNED + "&start_param=services",
    )
    expect(page.locator("#screen-customer-services")).to_be_visible()
    expect(page.locator("#screen-customer-services article")).to_have_count(5)
    assert not errors


@pytest.mark.parametrize(
    ("creator", "expected"),
    [(False, "screen-role-choice"), (True, "screen-blogger-dashboard")],
)
def test_max_services_back_returns_to_actual_home(page, creator, expected):
    class Network(FullServiceCatalogNetwork):
        def route(self, route):
            if route.request.url.endswith("/miniapp/api/me"):
                route.fulfill(
                    json={
                        "user_id": "synthetic",
                        "locale": "ru",
                        "country": "ru",
                        "currency_symbol": "₽",
                        "has_advertiser_profile": False,
                        "has_blogger_profile": creator,
                        "blogger_profile": {"confirmed": True}
                        if creator
                        else None,
                        "is_manager": False,
                    }
                )
            else:
                super().route(route)

    errors = open_app(
        page, Network(), "max", init_data=SIGNED + "&start_param=services"
    )
    services = page.locator("#screen-customer-services")
    expect(services).to_be_visible()
    services.locator("[data-umc-back]").first.click()
    expect(page.locator("#" + expected)).to_be_visible()
    assert not errors


@pytest.mark.parametrize("view", ["register-advertiser", "register-blogger"])
def test_max_signed_registration_launch(page, view):
    from tests.e2e.test_miniapp_registration_entry import ExplicitConsentNetwork

    network = ExplicitConsentNetwork()
    errors = open_app(
        page, network, "max", init_data=SIGNED + "&start_param=" + view
    )
    expect(
        page.locator("#screen-explicit-registration-consent")
    ).to_be_visible()
    page.locator("#accept-registration-consent").click()
    expect(page.locator("#screen-" + view)).to_be_visible()
    assert network.accepted
    assert not errors


@pytest.mark.parametrize("view", ["partner", "subscriptions"])
def test_max_cabinet_payload(page, view):
    from tests.e2e.test_miniapp_partner_ui import PartnerNetwork

    errors = open_app(
        page,
        PartnerNetwork("client"),
        "max",
        init_data=SIGNED + "&start_param=" + view,
    )
    expect(page.locator("#screen-" + view)).to_be_visible()
    assert not errors


def test_max_rating_uses_signed_order_read(page):
    from tests.e2e.test_customer_workflows_ui import ORDER, DeepLinkNetwork

    network = DeepLinkNetwork()
    signed = SIGNED + "&start_param=ratings_" + ORDER
    errors = open_app(page, network, "max", init_data=signed)
    expect(page.locator("#screen-customer-ratings")).to_be_visible()
    assert network.owner_reads[0]["order_id"] == ORDER
    assert network.owner_reads[0]["platform"] == "max"
    assert network.owner_reads[0]["init_data"] == signed
    assert not errors


@pytest.mark.parametrize(
    "start",
    ["partner&start_param=register-blogger", "ratings_invalid", "unknown"],
)
def test_max_ignores_invalid_launch(page, start):
    from tests.e2e.test_miniapp_design_system import MiniAppNetwork

    errors = open_app(
        page,
        MiniAppNetwork(),
        "max",
        init_data=SIGNED + "&start_param=" + start,
    )
    expect(page.locator("#screen-role-choice")).to_be_visible()
    assert not errors
