"""Preview or apply an approved RUB opening using the migration connection."""

import argparse
import asyncio
import os

from sqlalchemy import text

from ugc_bot.infrastructure.db.legacy_balances import transfer_balances
from ugc_bot.infrastructure.db.session import create_session_factory


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--apply", metavar="REVIEWED_FINGERPRINT")
    args = parser.parse_args()
    factory = create_session_factory(os.environ["DATABASE_URL"])
    try:
        async with factory.begin() as db:
            if args.apply is None:
                await db.execute(
                    text(
                        "SET TRANSACTION ISOLATION LEVEL "
                        "REPEATABLE READ READ ONLY"
                    )
                )
            plan = await transfer_balances(db, expected=args.apply)
        print("Applied" if args.apply else "Preview", plan)
    finally:
        await factory.kw["bind"].dispose()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        raise SystemExit(f"Transfer stopped ({type(exc).__name__})") from None
