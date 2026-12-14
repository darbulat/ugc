"""Rebuild MAX from the stable Telegram UI with only host-specific changes.

Run python -m tests.helpers.render_max_miniapp after editing app.html.
Both static entry points work without server-side template generation.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "src/ugc_bot/miniapp"
MAX_HOST = """    window.__miniapp_platform = 'max';

    var script = document.createElement('script');
    script.src = 'https://st.max.ru/js/max-web-app.js';
    window.__webAppReady = new Promise(function(resolve) {
      script.onload = function() {
        var wa = window.WebApp;
        if (wa) {
          // A launch parameter selects a screen, never a user.
          var params = new URLSearchParams(wa.initData || '');
          var launch = params.getAll('start_param');
          var target = launch.length === 1 ? launch[0] : '';
          var dest = new URL(location.href);
          var routes = [
            'view', 'order_id', 'screen', 'assignment', 'assignment_id',
            'checkout', 'selection', 'summary', 'campaign'
          ];
          var views = [
            'subscriptions', 'partner',
            'register-blogger', 'register-advertiser'
          ];
          var rating = /^ratings_[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
          var routed = routes.some(function(k) {
            return dest.searchParams.has(k);
          });
          if (!routed && !dest.hash) {
            if (views.includes(target)) {
              dest.searchParams.set('view', target);
            } else if (rating.test(target)) {
              dest.searchParams.set('screen', 'ratings');
              dest.searchParams.set('order_id', target.slice(8));
            }
            if (dest.href !== location.href) {
              history.replaceState(null, '', dest.href);
            }
          }
          if (typeof wa.ready === 'function') wa.ready();
          if (typeof wa.expand === 'function') wa.expand();
        }
        resolve();
      };
      script.onerror = function() { resolve(); };
    });
    document.head.appendChild(script);
  })();
  </script>
"""


def render_max():
    page = (ROOT / "app.html").read_text()

    def replace_once(old, new):
        nonlocal page
        if page.count(old) != 1:
            raise ValueError(f"Review MAX adapter for {old.splitlines()[0]}")
        page = page.replace(old, new)

    start = page.index("    window.__miniapp_platform = 'telegram';")
    sdk = '  <script src="https://telegram.org/js/telegram-web-app.js"></script>\n'
    replace_once(page[start : page.index(sdk) + len(sdk)], MAX_HOST)
    replace_once(
        "return (window.Telegram && window.Telegram.WebApp) || null;",
        "return window.WebApp || null;",
    )
    # MAX uses the shared shell's openLink handler for external links.
    start = page.index(
        "          anchor.addEventListener('click', function(event) {\n"
        "            var host = window.Telegram"
    )
    end = page.index("          parent.appendChild(anchor);", start)
    replace_once(page[start:end], "")
    # Admin payment reconciliation requires a Telegram-only signed launch.
    replace_once(
        '  <script src="/miniapp/umc-checkout-review.js" defer></script>\n', ""
    )
    start = page.index('  <dialog id="checkout-review"')
    end = page.index("  </dialog>\n", start) + len("  </dialog>\n")
    replace_once(page[start:end], "")
    return page


if __name__ == "__main__":
    (ROOT / "max_app.html").write_text(render_max())
