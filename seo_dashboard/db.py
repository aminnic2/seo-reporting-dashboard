import sqlite3
from pathlib import Path
from typing import Any


DEFAULT_DB_PATH = Path("seo_dashboard.sqlite3")


SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    domain TEXT NOT NULL UNIQUE,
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
"""


def connect(db_path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: Path = DEFAULT_DB_PATH) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with connect(db_path) as conn:
        conn.executescript(SCHEMA)
        ensure_column(conn, "runs", "site_health_json", "TEXT")


def ensure_column(conn: sqlite3.Connection, table: str, column: str, column_type: str) -> None:
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_type}")


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}


def rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [row_to_dict(row) or {} for row in rows]
