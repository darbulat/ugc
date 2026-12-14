"""Keep both public Mini App entry points in sync."""

from tests.helpers.render_max_miniapp import ROOT, render_max


def test_max_matches_shared_miniapp():
    assert (ROOT / "max_app.html").read_text() == render_max(), (
        "Run python -m tests.helpers.render_max_miniapp and review the diff"
    )
