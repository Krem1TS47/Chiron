"""Fail fast with a clear message when DATABASE_URL is unreachable."""

import sys
import time

from sqlalchemy import create_engine, text

from chiron.config import get_settings
from chiron.db.session import normalize_database_url

ATTEMPTS = 3


def main() -> None:
    engine = create_engine(
        normalize_database_url(get_settings().database_url),
        connect_args={"connect_timeout": 15},
    )
    # Neon suspends idle databases; the first connect wakes it.
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            print("Database reachable")
            return
        except Exception as exc:
            print(f"Connect attempt {attempt}/{ATTEMPTS} failed: {exc}")
            time.sleep(5 * attempt)
    print("::error::Cannot reach DATABASE_URL. Check the secret and that the Neon project exists.")
    sys.exit(1)


if __name__ == "__main__":
    main()
