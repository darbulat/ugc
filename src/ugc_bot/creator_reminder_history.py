"""Import both December reminder journals from stdin before enabling old drafts.

Pipe the complete December 9 and 15 JSONL journals in chronological order.
The default is a read-only count. Use --apply to enroll historical drafts once.
"""

import argparse
import asyncio
import json
import sys
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import func, literal, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ugc_bot.config import load_config
from ugc_bot.container import Container
from ugc_bot.infrastructure.db.creator_reminders import REMINDERS
from ugc_bot.infrastructure.db.models import BloggerProfileModel


def read_history(lines: Iterable[str]) -> dict[UUID, list[datetime]]:
    history: dict[UUID, list[datetime]] = defaultdict(list)
    # Never release the old cohort on an empty, partial or repeated export.
    expected = {"2026-12-09": 61, "2026-12-15": 59}
    totals: dict[str, int] = defaultdict(int)
    finished = set()
    for line in lines:
        record = json.loads(line)
        at = datetime.fromisoformat(record["at"])
        day = at.date().isoformat()
        if at.tzinfo is None or day not in expected:
            raise ValueError("Unexpected reminder journal date")
        if record["event"] == "send_finished":
            finished.add(day)
        if record["event"] != "result":
            continue
        if record["result"] != "accepted":
            raise ValueError("Unexpected delivery outcome")
        user_id = UUID(record["recipient"])
        prior = history[user_id]
        if prior and prior[-1].date() >= at.date():
            raise ValueError("Duplicate or unordered journal")
        prior.append(at)
        totals[day] += 1
    if totals != expected or finished != set(expected) or len(history) != 61:
        raise ValueError("Missing or incomplete reminder history")
    return dict(history)


async def enroll(
    db: AsyncSession, history: dict[UUID, list[datetime]], now: datetime
) -> None:
    h = REMINDERS.c
    # Include creators who finished between the campaign and migration in
    # conversion counts. Never recreate deleted profiles or overwrite a series.
    profile = BloggerProfileModel
    await db.execute(
        insert(REMINDERS)
        .from_select(
            ["user_id", "started_at", "history_pending"],
            select(profile.user_id, literal(now), literal(True)).where(
                profile.user_id.in_(history),
                profile.agreement_confirmed_at.is_not(None),
                profile.confirmed.is_(True),
            ),
        )
        .on_conflict_do_nothing(index_elements=[h.user_id])
    )
    for user_id, dates in history.items():
        await db.execute(
            REMINDERS.update()
            .where(h.user_id == user_id, h.history_pending.is_(True))
            .values(
                first_at=dates[0],
                first_state="accepted",
                second_at=dates[1] if len(dates) == 2 else None,
                second_state="accepted" if len(dates) == 2 else None,
            )
        )
    await db.execute(
        REMINDERS.update()
        .where(h.history_pending.is_(True))
        .values(history_pending=False, started_at=now)
    )


async def main(apply: bool) -> None:
    try:
        history = read_history(sys.stdin)
    except (ValueError, KeyError, TypeError):
        raise SystemExit("Invalid reminder journals") from None
    container = Container(load_config())
    try:
        transactions = container.transaction_manager
        if transactions is None:
            raise RuntimeError("Database unavailable")
        async with transactions.transaction() as db:
            if not apply:
                await db.execute(text("SET TRANSACTION READ ONLY"))
            count = await db.scalar(
                select(func.count())
                .select_from(REMINDERS)
                .where(REMINDERS.c.history_pending.is_(True))
            )
            if apply:
                await enroll(db, history, datetime.now(timezone.utc))
        print(json.dumps({"pending_before": count, "applied": apply}))
    finally:
        await container.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    asyncio.run(main(parser.parse_args().apply))
