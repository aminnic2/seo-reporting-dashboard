"""Database layer with a thin SQLite/Postgres abstraction.

Local/dev runs on SQLite (default). Production sets ``DATABASE_URL`` to a Postgres
URL and the SAME code runs on Postgres. We keep all existing SQL strings (which use
``?`` placeholders) unchanged and translate at the connection boundary, so the proven
queries are byte-for-byte identical on both engines. Only a few dialect details are
handled centrally: placeholder style, boolean params, RETURNING for new-row ids,
schema DDL types, and PRAGMA/introspection.
"""
import os
import re
import sqlite3
from pathlib import Path
from typing import Any


DEFAULT_DB_PATH = Path("seo_dashboard.sqlite3")
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()


def _is_postgres(url: str) -> bool:
    return url.startswith("postgres://") or url.startswith("postgresql://")


ENGINE = "postgres" if _is_postgres(DATABASE_URL) else "sqlite"


# --------------------------------------------------------------------------- #
# Schema (authored once for SQLite, transformed for Postgres)
# --------------------------------------------------------------------------- #
SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    name TEXT,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'client',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TEXT,
    FOREIGN KEY(user_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    domain TEXT NOT NULL UNIQUE,
    owner_user_id INTEGER,
    website_niche TEXT,
    target_market TEXT,
    target_language TEXT,
    description TEXT,
    concept TEXT,
    website_type TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    external_run_id TEXT,
    project_id INTEGER NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    crawl_limit INTEGER,
    max_iterations INTEGER,
    trigger_url TEXT,
    status TEXT NOT NULL DEFAULT 'complete',
    phases_completed TEXT,
    site_health_json TEXT,
    previous_run_id INTEGER,
    calculation_version TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(project_id) REFERENCES projects(id),
    FOREIGN KEY(previous_run_id) REFERENCES runs(id)
);

CREATE TABLE IF NOT EXISTS pages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    url TEXT NOT NULL,
    page_type TEXT,
    crawl_status TEXT,
    http_status INTEGER,
    is_indexable INTEGER,
    word_count INTEGER,
    raw_html_length INTEGER,
    text_length INTEGER,
    title TEXT,
    meta_description TEXT,
    h1 TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(run_id) REFERENCES runs(id)
);

CREATE TABLE IF NOT EXISTS page_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    page_id INTEGER NOT NULL,
    snapshot_taken_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    content_hash TEXT,
    visible_text TEXT,
    raw_html TEXT,
    FOREIGN KEY(page_id) REFERENCES pages(id)
);

CREATE TABLE IF NOT EXISTS keyword_data (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    keyword TEXT,
    country TEXT,
    language TEXT,
    monthly_search_volume INTEGER,
    trend_3_month TEXT,
    yoy_trend TEXT,
    competition TEXT,
    bid_range TEXT,
    category_target TEXT,
    source TEXT,
    FOREIGN KEY(run_id) REFERENCES runs(id)
);

CREATE TABLE IF NOT EXISTS internal_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    page_id INTEGER NOT NULL,
    target_url TEXT,
    anchor_text TEXT,
    is_internal INTEGER DEFAULT 1,
    anchor_context TEXT,
    in_content INTEGER DEFAULT 1,
    FOREIGN KEY(page_id) REFERENCES pages(id)
);

CREATE TABLE IF NOT EXISTS internal_link_evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    page_id INTEGER NOT NULL,
    direction TEXT,
    source_page_id INTEGER,
    target_page_id INTEGER,
    source_url TEXT,
    target_url TEXT,
    anchor_text TEXT,
    anchor_context TEXT,
    keyword TEXT,
    match_type TEXT,
    score REAL,
    status TEXT,
    recommendation TEXT,
    boilerplate_excluded INTEGER DEFAULT 0,
    FOREIGN KEY(run_id) REFERENCES runs(id),
    FOREIGN KEY(page_id) REFERENCES pages(id)
);

CREATE TABLE IF NOT EXISTS images (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    page_id INTEGER NOT NULL,
    src TEXT,
    alt TEXT,
    title TEXT,
    FOREIGN KEY(page_id) REFERENCES pages(id)
);

CREATE TABLE IF NOT EXISTS checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    page_id INTEGER NOT NULL,
    run_id INTEGER NOT NULL,
    check_type TEXT NOT NULL,
    score_numeric REAL,
    score_label TEXT,
    status TEXT,
    detail TEXT,
    recommendation TEXT,
    previous_value TEXT,
    change_direction TEXT,
    calculation_version TEXT,
    FOREIGN KEY(page_id) REFERENCES pages(id),
    FOREIGN KEY(run_id) REFERENCES runs(id)
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    page_id INTEGER,
    run_id INTEGER NOT NULL,
    check_type TEXT,
    priority TEXT,
    issue TEXT,
    what_found TEXT,
    why_it_matters TEXT,
    recommendation TEXT,
    status TEXT DEFAULT 'Open',
    done TEXT DEFAULT 'No',
    verification_needed INTEGER DEFAULT 1,
    FOREIGN KEY(page_id) REFERENCES pages(id),
    FOREIGN KEY(run_id) REFERENCES runs(id)
);

CREATE TABLE IF NOT EXISTS run_summary (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL UNIQUE,
    total_pages INTEGER,
    healthy_count INTEGER,
    needs_work_count INTEGER,
    critical_count INTEGER,
    open_tasks INTEGER,
    avg_readability_score REAL,
    avg_text_html_ratio REAL,
    mobile_critical_pages INTEGER,
    rich_snippet_missing_pages INTEGER,
    FOREIGN KEY(run_id) REFERENCES runs(id)
);

-- Off-Page / Recurring SEO module. Added additively -- never drops existing data.
CREATE TABLE IF NOT EXISTS recurring_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    baseline_run_id INTEGER,
    compare_run_id INTEGER,
    status TEXT NOT NULL DEFAULT 'complete',
    run_type TEXT DEFAULT 'manual',
    schedule_frequency TEXT,
    website_niche TEXT,
    description TEXT,
    competitor_suggestions TEXT,
    keyword_suggestions TEXT,
    gsc_property TEXT,
    ga4_property TEXT,
    notes TEXT,
    settings_json TEXT,
    created_by_user_id INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TEXT,
    FOREIGN KEY(project_id) REFERENCES projects(id),
    FOREIGN KEY(baseline_run_id) REFERENCES runs(id),
    FOREIGN KEY(compare_run_id) REFERENCES runs(id)
);

CREATE TABLE IF NOT EXISTS recurring_issue_rechecks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recurring_run_id INTEGER NOT NULL,
    page_id INTEGER,
    page_url TEXT,
    check_type TEXT,
    issue TEXT,
    previous_status TEXT,
    current_status TEXT,
    result TEXT,
    what_found TEXT,
    recommendation TEXT,
    priority TEXT,
    done TEXT DEFAULT 'No',
    next_action TEXT,
    FOREIGN KEY(recurring_run_id) REFERENCES recurring_runs(id)
);

CREATE TABLE IF NOT EXISTS gsc_query_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recurring_run_id INTEGER NOT NULL,
    page_url TEXT,
    query TEXT,
    clicks INTEGER,
    impressions INTEGER,
    ctr REAL,
    avg_position REAL,
    opportunity_type TEXT,
    what_found TEXT,
    recommendation TEXT,
    FOREIGN KEY(recurring_run_id) REFERENCES recurring_runs(id)
);

CREATE TABLE IF NOT EXISTS trend_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recurring_run_id INTEGER NOT NULL,
    keyword TEXT,
    trend_direction TEXT,
    region TEXT,
    timeframe TEXT,
    what_found TEXT,
    recommendation TEXT,
    suggested_action TEXT,
    FOREIGN KEY(recurring_run_id) REFERENCES recurring_runs(id)
);

CREATE TABLE IF NOT EXISTS ga4_behavior_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recurring_run_id INTEGER NOT NULL,
    page_url TEXT,
    sessions INTEGER,
    users INTEGER,
    views INTEGER,
    engagement_rate REAL,
    bounce_rate REAL,
    avg_engagement_time REAL,
    conversions REAL,
    weak_page_reason TEXT,
    what_found TEXT,
    recommendation TEXT,
    FOREIGN KEY(recurring_run_id) REFERENCES recurring_runs(id)
);

CREATE TABLE IF NOT EXISTS blog_opportunities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recurring_run_id INTEGER NOT NULL,
    blog_topic TEXT,
    target_keyword TEXT,
    source_of_opportunity TEXT,
    search_demand_evidence TEXT,
    suggested_title TEXT,
    suggested_outline TEXT,
    internal_links_to_add TEXT,
    suggested_anchor_text TEXT,
    external_link_suggestions TEXT,
    priority TEXT,
    what_found TEXT,
    recommendation TEXT,
    FOREIGN KEY(recurring_run_id) REFERENCES recurring_runs(id)
);

CREATE TABLE IF NOT EXISTS recurring_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recurring_run_id INTEGER NOT NULL,
    task TEXT,
    category TEXT,
    page_url TEXT,
    priority TEXT,
    what_found TEXT,
    recommendation TEXT,
    owner TEXT,
    status TEXT DEFAULT 'Open',
    due_date TEXT,
    recheck_needed TEXT DEFAULT 'No',
    FOREIGN KEY(recurring_run_id) REFERENCES recurring_runs(id)
);

CREATE TABLE IF NOT EXISTS recurring_report_summary (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recurring_run_id INTEGER NOT NULL UNIQUE,
    total_issues INTEGER,
    fixed_count INTEGER,
    still_open_count INTEGER,
    improved_count INTEGER,
    declined_count INTEGER,
    not_rechecked_count INTEGER,
    new_opportunities INTEGER,
    executive_summary TEXT,
    FOREIGN KEY(recurring_run_id) REFERENCES recurring_runs(id)
);

-- Website-level integrations/connections (Phase 4). One row per (project, type).
-- Stores ONLY property ids/settings/status/test results — never any credentials.
CREATE TABLE IF NOT EXISTS project_integrations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    integration_type TEXT NOT NULL,
    status TEXT,
    property_value TEXT,
    settings_json TEXT,
    last_tested_at TEXT,
    last_test_status TEXT,
    last_test_message TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT,
    FOREIGN KEY(project_id) REFERENCES projects(id),
    UNIQUE(project_id, integration_type)
);

-- Per-website Google OAuth tokens (Phase 4.1). The refresh token is encrypted (Fernet)
-- inside token_enc and isolated from project_integrations (which rendering reads).
-- google_email, scopes and expiry are non-secret display/metadata.
CREATE TABLE IF NOT EXISTS oauth_connections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    integration_type TEXT NOT NULL,
    google_email TEXT,
    scopes TEXT,
    token_expiry TEXT,
    token_enc TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT,
    FOREIGN KEY(project_id) REFERENCES projects(id),
    UNIQUE(project_id, integration_type)
);
"""


def _to_postgres_schema(sqlite_schema: str) -> str:
    """Transform the SQLite DDL into equivalent Postgres DDL (kept in sync automatically)."""
    s = sqlite_schema.replace("PRAGMA journal_mode=WAL;", "")
    s = s.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY")
    s = re.sub(r"\bREAL\b", "DOUBLE PRECISION", s)
    s = s.replace("DEFAULT CURRENT_TIMESTAMP", "DEFAULT (now()::text)")
    return s


def _split_statements(script: str) -> list[str]:
    return [stmt.strip() for stmt in script.split(";") if stmt.strip()]


# --------------------------------------------------------------------------- #
# Connection wrapper (uniform API for both engines)
# --------------------------------------------------------------------------- #
class DBConn:
    """Wraps a sqlite3 or psycopg connection with a uniform ``execute``.

    Keeps existing ``?``-placeholder SQL working on both engines, coerces Python
    bools to ints for Postgres INTEGER columns, and commits/closes on context exit.
    """

    def __init__(self, raw: Any, engine: str) -> None:
        self._raw = raw
        self.engine = engine

    def execute(self, sql: str, params: Any = ()):  # noqa: ANN401
        params = tuple(params or ())
        if self.engine == "postgres":
            sql = sql.replace("?", "%s")
            params = tuple(int(p) if isinstance(p, bool) else p for p in params)
        return self._raw.execute(sql, params)

    def executescript(self, script: str) -> None:
        if self.engine == "sqlite":
            self._raw.executescript(script)
            return
        for stmt in _split_statements(script):
            self._raw.execute(stmt)

    def cursor(self):
        return self._raw.cursor()

    def commit(self) -> None:
        self._raw.commit()

    def rollback(self) -> None:
        self._raw.rollback()

    def close(self) -> None:
        try:
            self._raw.close()
        except Exception:
            pass

    def __enter__(self) -> "DBConn":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        try:
            if exc_type is None:
                self._raw.commit()
            else:
                self._raw.rollback()
        finally:
            self.close()
        return False


def connect(db_path: Path | str = DEFAULT_DB_PATH) -> DBConn:
    if ENGINE == "postgres":
        import psycopg
        from psycopg.rows import dict_row

        raw = psycopg.connect(DATABASE_URL, row_factory=dict_row)
        return DBConn(raw, "postgres")
    raw = sqlite3.connect(str(db_path))
    raw.row_factory = sqlite3.Row
    return DBConn(raw, "sqlite")


def init_db(db_path: Path | str = DEFAULT_DB_PATH) -> None:
    if ENGINE == "sqlite":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    schema = SCHEMA if ENGINE == "sqlite" else _to_postgres_schema(SCHEMA)
    with connect(db_path) as conn:
        conn.executescript(schema)
        ensure_column(conn, "runs", "site_health_json", "TEXT")
        for col in ("owner_user_id INTEGER", "website_niche TEXT", "target_market TEXT",
                    "target_language TEXT", "description TEXT", "concept TEXT", "website_type TEXT"):
            name, _, ctype = col.partition(" ")
            ensure_column(conn, "projects", name, ctype)
        # audit settings snapshot (what the user submitted when starting the run)
        for col in ("settings_json TEXT", "keyword_file_name TEXT", "keyword_rows_count INTEGER",
                    "created_by_user_id INTEGER", "keyword_file_blob BLOB"):
            name, _, ctype = col.partition(" ")
            ensure_column(conn, "runs", name, ctype)
        # content-link metadata on existing databases
        ensure_column(conn, "internal_links", "anchor_context", "TEXT")
        ensure_column(conn, "internal_links", "in_content", "INTEGER")
        # project identity + lifecycle
        ensure_column(conn, "projects", "canonical_domain", "TEXT")
        ensure_column(conn, "projects", "archived", "INTEGER")
        # GA4 behavior (Phase 3): users + views on existing databases (additive, safe)
        ensure_column(conn, "ga4_behavior_checks", "users", "INTEGER")
        ensure_column(conn, "ga4_behavior_checks", "views", "INTEGER")
        # Connections (Phase 4.1): how a connection was made + which Google account
        ensure_column(conn, "project_integrations", "auth_mode", "TEXT")
        ensure_column(conn, "project_integrations", "google_email", "TEXT")
        # Blog Opportunities (Phase 5): additive output columns
        ensure_column(conn, "blog_opportunities", "suggested_url", "TEXT")
        ensure_column(conn, "blog_opportunities", "done", "TEXT")
        ensure_column(conn, "blog_opportunities", "next_action", "TEXT")
        # Phase 5.1: existing target page (clickable) vs proposed URL (suggested_url, not a live page)
        ensure_column(conn, "blog_opportunities", "target_page", "TEXT")


def ensure_column(conn: DBConn, table: str, column: str, column_type: str) -> None:
    if conn.engine == "sqlite":
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    else:
        existing = {
            row["column_name"]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = ?", (table,)
            ).fetchall()
        }
        column_type = re.sub(r"\bREAL\b", "DOUBLE PRECISION", column_type)
        column_type = re.sub(r"\bBLOB\b", "BYTEA", column_type)
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_type}")


def insert_returning_id(conn: DBConn, sql: str, params: Any = ()) -> int:
    """Run an INSERT and return the new row id (handles SQLite lastrowid vs PG RETURNING)."""
    if conn.engine == "postgres":
        cur = conn.execute(sql.rstrip().rstrip(";") + " RETURNING id", params)
        row = cur.fetchone()
        return int(row["id"])
    cur = conn.execute(sql, params)
    return int(cur.lastrowid)


def row_to_dict(row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    if isinstance(row, dict):
        return dict(row)
    return {key: row[key] for key in row.keys()}


def rows_to_dicts(rows: list[Any]) -> list[dict[str, Any]]:
    return [row_to_dict(row) or {} for row in rows]
