"""One decision per delivered order/creator pair, independent of transport."""

from datetime import timedelta

WINDOW = timedelta(hours=72)
EXTENSION = timedelta(days=7)
LEASE = timedelta(minutes=5)
SIDES = ("creator", "client")
FINAL = {"worked", "not_agreed", "silent"}
REVIEW = {"problem", "undelivered"}


def decision(row, now):
    """Return a state and the next point at which the scheduler is needed."""
    if row.get("financial_assignment_id"):
        return "worked", None
    if row.get("phase") in FINAL | REVIEW:
        return row["phase"], None
    answers = {row[f"{side}_answer"] for side in SIDES} - {None}
    if disputed(answers, row["url"]):
        return "problem", None
    if "working" in answers:
        due = (
            max(
                row[f"{s}_answered_at"]
                for s in SIDES
                if row[f"{s}_answer"] == "working"
            )
            + EXTENSION
        )
        return "working", due
    missing = [s for s in SIDES if row[f"{s}_answer"] is None]
    if not missing:
        return row["creator_answer"], None
    if (
        not answers
        and not row.get("renewed")
        and now < row["contact_at"] + EXTENSION
    ):
        return "waiting", row["contact_at"] + EXTENSION
    phase = "confirming" if answers else "waiting"
    return _window(row, now, missing, phase, answers)


def _window(row, now, missing, phase, answers):
    timers = []
    for side in missing:
        sent = row.get(f"{side}_sent")
        if sent:
            timers.append(sent + WINDOW)
            continue
        claim = row.get(f"{side}_claim")
        if claim and claim + LEASE <= now:
            return "undelivered", None
        if not claim:
            return phase, now
    if any(not row.get(f"{side}_sent") for side in missing):
        return phase, min(
            row[f"{s}_claim"] + LEASE
            for s in missing
            if not row.get(f"{s}_sent")
        )
    deadline = max(timers)
    if now < deadline:
        return phase, deadline
    return next(iter(answers), "silent"), None


def disputed(answers, url):
    return "problem" in answers or (
        "not_agreed" in answers and (len(answers) > 1 or bool(url))
    )
