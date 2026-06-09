"""Validate the database connection + schema for the configured engine.

Run this once on the server right after setting DATABASE_URL, BEFORE the first audit,
to confirm Postgres works end-to-end:

    DATABASE_URL=postgresql://seo:PASS@db:5432/seo python scripts/db_selfcheck.py

With no DATABASE_URL it checks the local SQLite path instead. Non-destructive
(creates the schema if missing and lists tables; writes nothing else).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from seo_dashboard import db  # noqa: E402

EXPECTED = {
    "users", "sessions", "projects", "runs", "pages", "page_snapshots",
    "keyword_data", "internal_links", "images", "checks", "tasks", "run_summary",
}


def main() -> None:
    path = os.environ.get("SEO_DASHBOARD_DB", "seo_dashboard.sqlite3")
    print("engine:", db.ENGINE)
    db.init_db(path)
    with db.connect(path) as conn:
        if db.ENGINE == "postgres":
            rows = conn.execute(
                "SELECT table_name AS n FROM information_schema.tables WHERE table_schema = 'public'"
            ).fetchall()
        else:
            rows = conn.execute("SELECT name AS n FROM sqlite_master WHERE type = 'table'").fetchall()
        tables = {db.row_to_dict(r)["n"] for r in rows}
        # round-trip sanity: a trivial query must succeed
        conn.execute("SELECT 1").fetchone()
    print("tables present:", sorted(tables))
    missing = EXPECTED - tables
    if missing:
        raise SystemExit(f"MISSING TABLES: {sorted(missing)}")
    print("OK: all expected tables present, connection works.")


if __name__ == "__main__":
    main()
