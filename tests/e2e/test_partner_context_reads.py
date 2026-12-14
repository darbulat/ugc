"""Shared permission reads must stay local to one verified session."""

from urllib.parse import urlparse

import pytest

from tests.e2e.test_customer_workflows_ui import SIGNED, CustomerNetwork
from tests.e2e.test_miniapp_design_system import open_app

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.timeout(30),
    pytest.mark.parametrize("platform", ["telegram", "max"]),
]

CONTEXT = "/miniapp/api/admin/partners/context"


@pytest.mark.parametrize("role", ["new", "customer", "creator", "manager"])
def test_one_partner_context_on_start(page, platform, role):
    network = CustomerNetwork()
    network.registered = role == "customer"
    network.blogger_registered = role == "creator"
    network.manager = role == "manager"
    calls = []
    page.on(
        "request",
        lambda req: (
            calls.append(req.method)
            if urlparse(req.url).path == CONTEXT
            else None
        ),
    )
    errors = open_app(page, network, platform, native=True, init_data=SIGNED)
    page.wait_for_load_state("networkidle")
    assert calls == ["POST"]
    assert not errors


def test_context_retry_switch_disposal_and_mutations(page, platform):
    errors = open_app(page, CustomerNetwork(), platform, init_data=SIGNED)
    page.wait_for_function("() => window.__umcAppReady === true")
    result = page.evaluate(
        """async () => {
          const endpoint = '/admin/partners/context';
          const context = window.__umcAppBridge.createRequestContext;
          // Finish any startup read before counting the controlled fetches.
          // The separate startup test verifies deduplication on initial load.
          await context().request(endpoint, {});
          const original = window.fetch;
          const pending = [];
          window.fetch = () => new Promise(resolve => pending.push(resolve));
          const finish = (i, status=200) => pending[i](
            new Response(JSON.stringify(
            status === 200 ? {capabilities:{flag:i}} : {detail:'forbidden'}
          ), {status}));
          const read = b => b.request(endpoint, {}).then(
            v=>v.capabilities.flag, e=>e.status);
          try {
            const a=context(), b=context();
            const one=read(a), two=read(b);
            if (pending.length!==1) return 'unshared';
            a.dispose();
            finish(0);
            const disposed=await Promise.all([one,two]);
            const denied=read(b), alsoDenied=read(context());
            if (pending.length!==2) return 'cached or unshared';
            finish(1,403);
            const failures=await Promise.all([denied,alsoDenied]);
            const old=read(b);
            window._me.user_id='synthetic-replacement';
            const fresh=context(), next=read(fresh);
            if (pending.length!==4) return 'shared across accounts';
            finish(2);
            const oldResult=await old;
            const another=read(context());
            if (pending.length!==4) return 'lost fresh request';
            finish(3);
            const current=await Promise.all([next,another]);
            const writes=[
              fresh.request('/orders',{}),fresh.request('/orders',{}),
              fresh.request(endpoint,{page:1}),fresh.request(endpoint,{page:1}),
              fresh.request(endpoint,{}, {signal:new AbortController().signal}),
              fresh.request(endpoint,{}, {signal:new AbortController().signal})
            ];
            if (pending.length!==10) return 'joined other requests';
            for(let i=4;i<10;i++) finish(i);
            await Promise.all(writes);
            return {disposed,failures,oldResult,current};
          } finally {window.fetch=original;}
        }"""
    )
    assert result == {
        "disposed": [401, 0],
        "failures": [403, 403],
        "oldResult": 401,
        "current": [3, 3],
    }
    assert not errors
