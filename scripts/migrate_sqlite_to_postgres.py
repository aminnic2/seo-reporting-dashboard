"""One-time data migration: copy an existing SQLite database into Postgres.

Usage (run once, on the server, after Postgres is up and DATABASE_URL is set):

    DATABASE_URL=postgresql://seo:PASS@db:5432/seo \
    SQLITE_PATH=/data/seo_dashboard.sqlite3 \
    python scripts/migrate_sqlite_to_postgres.py

Safe to re-run: rows that already exist (same id) are skipped (ON CONFLICT DO NOTHING).
It creates the Postgres schema first, copies each table preserving ids, then fixes the
identity sequences so new inserts continue from the right number.
"""
import os
import sqlite3
import sys

import psycopg

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from seo_dashboard import db as dbmod  # noqa: E402

# FK-safe order (parents before children).
TABLES = [
    "users", "projects", "runs", "pages", "page_snapshots", "keyword_data",
    "internal_links", "images", "checks", "tasks", "run_summary", "sessions",
]


def main() -> None:
    sqlite_path = os.environ.get("SQLITE_PATH") or (sys.argv[1] if len(sys.argv) > 1 else "seo_dashboard.sqlite3")
    pg_url = os.environ.get("DATABASE_URL")
    if not pg_url or not (pg_url.startswith("postgres://") or pg_url.startswith("postgresql://")):
        raise SystemExit("Set DATABASE_URL to your Postgres URL first.")
    if not os.path.exists(sqlite_path):
        raise SystemExit(f"SQLite file not found: {sqlite_path}")

    src = sqlite3.connect(sqlite_path)
    src.row_factory = sqlite3.Row
    dst = psycopg.connect(pg_url)

    # 1) create the Postgres schema
    schema = dbmod._to_postgres_schema(dbmod.SCHEMA)
    with dst.cursor() as cur:
        for stmt in dbmod._split_statements(schema):
            cur.execute(stmt)
    dst.commit()
    print("schema ready on Postgres")

    # 2) copy each table, preserving ids
    for table in TABLES:
        cols = [r[1] for r in src.execute(f"PRAGMA table_info({table})").fetchall()]
        if not cols:
            print(f"skip {table}: not present in source")
            continue
        rows = src.execute(f"SELECT {', '.join(cols)} FROM {table}").fetchall()
        if not rows:
            print(f"{table}: 0 rows")
            continue
        collist = ", ".join(cols)
        placeholders = ", ".join(["%s"] * len(cols))
        sql = f"INSERT INTO {table} ({collist}) VALUES ({placeholders}) ON CONFLICT DO NOTHING"
        with dst.cursor() as cur:
            for row in rows:
                cur.execute(sql, tuple(row[c] for c in cols))
            if "id" in cols:
                cur.execute(
                    f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                    f"COALESCE((SELECT MAX(id) FROM {table}), 1))"
                )
        dst.commit()
        print(f"migrated {table}: {len(rows)} rows")

    src.close()
    dst.close()
    print("done.")


if __name__ == "__main__":
    main()
