# HeArt — invented by John Pierce Davis Jr., Inventor and CEO.
"""Sweep match freeze state for verification lapses (design §3.4).

A match freezes when a party's verification lapses and resumes on its own
when both parties are verified again. The gates enforce that on every
write regardless of this script — the sweeper only keeps the STORED
status current so GET /matches shows the truth without waiting for
someone to write. It writes NO audit events (status flips are derived
state, not transitions) and touches no ended match.

Runs against the production database (DATABASE_URL), where the schema
comes from supabase/migrations/ — it deliberately does NOT call init_db
(create_all would mask a missing migration).

Usage:
    cd api && ../.venv/bin/python scripts/sweep_verification.py

Scheduling is a deploy decision (cron / Render cron job); this script is
the unit that gets scheduled. Safe to run concurrently with the API: the
sweep is one transaction of derived-state updates.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import verification  # noqa: E402
from app.db import SessionLocal  # noqa: E402


def main() -> int:
    db = SessionLocal()
    try:
        result = verification.sweep_match_statuses(db)
    finally:
        db.close()
    print(
        "match sweep: checked={checked} frozen={frozen} unfrozen={unfrozen}".format(**result)
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
