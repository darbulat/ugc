"""Standalone Prometheus target isolated from business workers."""

import logging
import os
import time
from datetime import datetime, timezone

from prometheus_client import CollectorRegistry, Gauge, start_http_server
from sqlalchemy import text

from ugc_bot.infrastructure.db.session import create_db_engine
from ugc_bot.metrics.funnel import (
    CHANNELS,
    STEPS,
    funnel_query,
    queue_query,
    window_end,
)

OUTCOMES = (
    "paid",
    "failed",
    "invoice_failed",
    "invoice_unknown",
    "browser_failed",
    "browser_review",
)
INTERVAL = 300
LABELS = ("period", "channel", "role", "step")


def _initialize_steps(*metrics):
    for period in ("current", "previous"):
        for channel in CHANNELS:
            for role, steps in STEPS.items():
                for step in steps:
                    for metric in metrics:
                        metric.labels(period, channel, role, step).set(0)


def _counts(registry, rows):
    unique = Gauge(
        "ugc_funnel_unique",
        "Distinct accounts or orders",
        LABELS,
        registry=registry,
    )
    cohort = Gauge(
        "ugc_funnel_cohort",
        "Distinct subjects entering in this window",
        LABELS,
        registry=registry,
    )
    last = Gauge(
        "ugc_funnel_last_timestamp_seconds",
        "Last step in window",
        LABELS,
        registry=registry,
    )
    attempts = Gauge(
        "ugc_funnel_events",
        "Step occurrences including retries",
        LABELS,
        registry=registry,
    )
    actual = Gauge(
        "ugc_funnel_attributed_events",
        "Recorded channel, not account origin",
        ("period", "source", "step"),
        registry=registry,
    )
    outcomes = Gauge(
        "ugc_order_outcomes_15m",
        "Distinct orders per outcome in 15 minutes",
        ("outcome",),
        registry=registry,
    )
    for outcome in OUTCOMES:
        outcomes.labels(outcome).set(0)
    _initialize_steps(unique, cohort, attempts)
    for row in rows:
        key = (row.period, row.channel, row.role, row.step)
        unique.labels(*key).set(row.unique_count)
        cohort.labels(*key).set(row.cohort)
        attempts.labels(*key).set(row.events)
        last.labels(*key).set(row.latest.timestamp())
        if (
            row.period == "current"
            and row.role == "order"
            and row.step in OUTCOMES
        ):
            outcomes.labels(row.step).inc(row.recent)
        if row.step in (
            "code",
            "complete",
            "verified",
            "consent",
        ) and row.role in ("creator", "account"):
            for channel in ("telegram", "max", "miniapp"):
                actual.labels(row.period, channel, row.step).inc(
                    getattr(row, channel)
                )


def _queue(registry, rows, now):
    size = Gauge(
        "ugc_payment_receipts",
        "Receipts awaiting processing or review",
        ["state"],
        registry=registry,
    )
    age = Gauge(
        "ugc_payment_oldest_seconds",
        "Oldest receipt age",
        ["state"],
        registry=registry,
    )
    for state in ("pending", "processing", "unresolved"):
        size.labels(state).set(0)
        age.labels(state).set(0)
    for row in rows:
        size.labels(row.state).set(row.size)
        age.labels(row.state).set((now - row.oldest).total_seconds())


def snapshot(engine, now):
    end = window_end(now)
    registry = CollectorRegistry()
    with engine.begin() as db:
        db.execute(
            text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        )
        db.execute(text("SET LOCAL statement_timeout = '4s'"))
        db.execute(text("SET LOCAL lock_timeout = '300ms'"))
        rows = db.execute(funnel_query(end)).all()
        queue = db.execute(queue_query(now)).all()
    _counts(registry, rows)
    _queue(registry, queue, now)
    Gauge(
        "ugc_funnel_cutoff_timestamp_seconds",
        "Exclusive end of current day window",
        registry=registry,
    ).set(end.timestamp())
    return registry


class Exporter:
    """Replace the entire snapshot on refresh. Never publish a partial zero."""

    def __init__(self):
        self.current = CollectorRegistry()

    def refresh(self, engine):
        try:
            new = snapshot(engine, datetime.now(timezone.utc))
            ok = True
        except Exception:
            logging.warning("Funnel snapshot unavailable")
            new = CollectorRegistry()
            ok = False
        Gauge(
            "ugc_funnel_snapshot_ok", "Last refresh succeeded", registry=new
        ).set(ok)
        self.current = new

    def collect(self):
        return self.current.collect()


def main():
    registry = CollectorRegistry()
    exporter = Exporter()
    registry.register(exporter)
    engine = create_db_engine(os.environ["DATABASE_URL"], pool_timeout=3)
    start_http_server(9196, registry=registry)
    while True:
        exporter.refresh(engine)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
