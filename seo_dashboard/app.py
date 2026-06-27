import csv
import io
import json
import os
import time
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from . import auth

from .calculations import (
    CALCULATION_VERSION,
    clean_text,
    content_hash,
    flesch_score,
    image_alt_status,
    keyword_density,
    meaningful_words,
    mobile_status,
    readability_status,
    schema_status,
    score_anchor,
    select_keyword,
    status_from_ratio,
    text_html_ratio,
)
from .crawler import crawl_site, mark_sitewide_links
from .pdf import simple_pdf
from .db import DEFAULT_DB_PATH, connect, init_db, insert_returning_id, row_to_dict, rows_to_dicts


DB_PATH = Path(os.environ.get("SEO_DASHBOARD_DB", str(DEFAULT_DB_PATH)))
app = FastAPI(title="SEO Dashboard", version="0.1.0")


# --- Authentication -----------------------------------------------------------
# Session-cookie login backed by the users/sessions tables (see auth.py). The API
# endpoints n8n calls (/crawl, /ingest, /healthz) and the login pages stay open.
DASHBOARD_BASE_URL = os.environ.get("DASHBOARD_BASE_URL", "").rstrip("/")
# PageSpeed key is read from the server env (never typed into the form).
PAGESPEED_API_KEY = os.environ.get("PAGESPEED_API_KEY", "").strip()
# Paths that never require a logged-in user.
_AUTH_EXEMPT_EXACT = {"/healthz", "/crawl", "/ingest", "/login", "/logout", "/docs", "/openapi.json", "/redoc"}
_AUTH_EXEMPT_PREFIX = ("/static/",)


def _is_exempt(path: str) -> bool:
    return path in _AUTH_EXEMPT_EXACT or any(path.startswith(p) for p in _AUTH_EXEMPT_PREFIX)


@app.middleware("http")
async def _session_auth(request: Request, call_next):
    request.state.user = None
    if _is_exempt(request.url.path):
        return await call_next(request)
    token = request.cookies.get(auth.SESSION_COOKIE)
    user = None
    if token:
        try:
            with connect(DB_PATH) as conn:
                user = auth.get_session_user(conn, token)
        except Exception:
            user = None
    if not user:
        return RedirectResponse("/login", status_code=302)
    request.state.user = user
    return await call_next(request)


def public_base_url(request: Request) -> str:
    """Base URL for share/redirect links. Prefers DASHBOARD_BASE_URL (the public
    domain, e.g. https://your-dashboard-host.example.com); otherwise uses the request's own host."""
    return DASHBOARD_BASE_URL or str(request.base_url).rstrip("/")


def site_name(domain: Any) -> str:
    """Clean display name for an audited website, e.g. 'example-shop.ch' from 'https://example-shop.ch/'."""
    d = str(domain or "").strip()
    if not d:
        return ""
    netloc = urlparse(d if "//" in d else "//" + d).netloc
    return (netloc or d).rstrip("/")


class ProjectIn(BaseModel):
    name: str
    domain: str
    website_niche: str | None = None
    target_market: str | None = None
    target_language: str | None = None
    description: str | None = None
    concept: str | None = None
    website_type: str | None = None
    competitor_suggestions: list[str] = Field(default_factory=list)
    keyword_suggestions: list[str] = Field(default_factory=list)


class RunIn(BaseModel):
    run_id: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    crawl_limit: int | None = None
    max_iterations: int | None = None
    trigger_url: str | None = None
    status: str = "complete"
    phases_completed: list[str] = Field(default_factory=list)


class LinkIn(BaseModel):
    target_url: str | None = None
    anchor_text: str | None = None
    is_internal: bool = True
    anchor_context: str | None = None
    in_content: bool = True


class ImageIn(BaseModel):
    src: str | None = None
    alt: str | None = None
    title: str | None = None


class PageIn(BaseModel):
    url: str
    page_type: str | None = None
    crawl_status: str | None = None
    http_status: int | None = None
    is_indexable: bool | None = None
    is_redirect: bool | None = None
    is_broken: bool | None = None
    redirect_target: str | None = None
    title: str | None = None
    meta_description: str | None = None
    h1: str | None = None
    visible_text: str | None = None
    raw_html: str | None = None
    pagespeed_status: str | None = None
    lcp_seconds: float | None = None
    tbt_ms: float | None = None
    cls: float | None = None
    performance_score: float | None = None
    internal_links: list[LinkIn] = Field(default_factory=list)
    images: list[ImageIn] = Field(default_factory=list)


class KeywordRowIn(BaseModel):
    keyword: str | None = None
    country: str | None = None
    language: str | None = None
    monthly_search_volume: int | None = None
    trend_3_month: str | None = None
    yoy_trend: str | None = None
    competition: str | None = None
    bid_range: str | None = None
    category_target: str | None = None
    source: str | None = "uploaded_file"
    extra: dict[str, Any] = Field(default_factory=dict)


class SiteHealthIn(BaseModel):
    sitemap_found: bool | None = None
    sitemap_status: str | None = None
    sitemap_type: str | None = None
    sitemap_url: str | None = None
    urls_found: int | None = None
    crawled_pages: int | None = None
    indexable_pages: int | None = None
    noindex_pages: int | None = None
    redirects_count: int | None = None
    broken_pages_count: int | None = None
    affected_urls: list[str] = Field(default_factory=list)
    pagespeed_status: str | None = None
    lcp_seconds: float | None = None
    tbt_ms: float | None = None
    cls: float | None = None
    performance_score: float | None = None
    robots_txt_exists: bool | None = None
    robots_summary: str | None = None
    robots_recommendation: str | None = None
    server_behavior_summary: str | None = None
    server_behavior_recommendation: str | None = None
    proper_404_status_code: int | None = None
    proper_404_url: str | None = None
    proper_404_final_url: str | None = None
    proper_404_status: str | None = None
    proper_404_detail: str | None = None
    proper_404_recommendation: str | None = None


class IngestPayload(BaseModel):
    project: ProjectIn
    run: RunIn
    site_health: SiteHealthIn | None = None
    pages: list[PageIn] = Field(default_factory=list)
    keyword_data: list[KeywordRowIn] = Field(default_factory=list)


@app.on_event("startup")
def startup() -> None:
    init_db(DB_PATH)
    try:
        auth.seed_admin(DB_PATH)
    except Exception:
        pass


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


# --- Login / logout ----------------------------------------------------------
def login_page(error: str = "") -> str:
    err_html = f"<p class='err'>{escape(error)}</p>" if error else ""
    return f"""<!doctype html><html><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1"><title>Sign in · SEO Dashboard</title>
    <style>
      body {{ font-family: Arial, sans-serif; background: #0f1220; color: #111; display: flex; min-height: 100vh; align-items: center; justify-content: center; margin: 0; }}
      .card {{ background: #fff; padding: 32px; border-radius: 12px; width: 320px; box-shadow: 0 12px 40px rgba(0,0,0,.35); }}
      h1 {{ font-size: 20px; margin: 0 0 4px; }}
      p.sub {{ color: #666; font-size: 13px; margin: 0 0 20px; }}
      label {{ display: block; font-size: 13px; margin: 12px 0 4px; }}
      input {{ width: 100%; box-sizing: border-box; padding: 10px; border: 1px solid #ccc; border-radius: 6px; font-size: 14px; }}
      button {{ width: 100%; margin-top: 18px; padding: 11px; border: 0; border-radius: 6px; background: #0b57d0; color: #fff; font-size: 15px; cursor: pointer; }}
      button:hover {{ background: #0944a8; }}
      .err {{ background: #fdecea; color: #b3261e; padding: 8px 10px; border-radius: 6px; font-size: 13px; margin: 0 0 8px; }}
    </style></head><body>
    <form class="card" method="post" action="/login">
      <h1>SEO Dashboard</h1>
      <p class="sub">Sign in to continue</p>
      {err_html}
      <label>Email or username</label>
      <input name="email" autofocus autocomplete="username">
      <label>Password</label>
      <input name="password" type="password" autocomplete="current-password">
      <button type="submit">Sign in</button>
    </form></body></html>"""


@app.get("/login", response_class=HTMLResponse)
def login_form() -> HTMLResponse:
    return HTMLResponse(login_page())


@app.post("/login")
def login_submit(email: str = Form(""), password: str = Form("")):
    with connect(DB_PATH) as conn:
        user = auth.get_user_by_login(conn, email)
        if not user or not user.get("is_active") or not auth.verify_password(password, user.get("password_hash")):
            return HTMLResponse(login_page("Invalid email or password."), status_code=401)
        token = auth.create_session(conn, int(user["id"]))
        conn.commit()
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(
        auth.SESSION_COOKIE, token, httponly=True, samesite="lax",
        max_age=auth.SESSION_DAYS * 86400, secure=auth.COOKIE_SECURE, path="/",
    )
    return resp


@app.get("/logout")
def logout(request: Request):
    token = request.cookies.get(auth.SESSION_COOKIE)
    if token:
        with connect(DB_PATH) as conn:
            auth.delete_session(conn, token)
            conn.commit()
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(auth.SESSION_COOKIE, path="/")
    return resp


def _persist_payload(payload: IngestPayload) -> tuple[int, int, int]:
    """Store one run + its pages and compute all checks. Shared by /ingest and /crawl."""
    init_db(DB_PATH)
    with connect(DB_PATH) as conn:
        project_id = upsert_project(conn, payload.project)
        previous_run_id = get_previous_run_id(conn, project_id)
        run_id = create_run(conn, project_id, previous_run_id, payload.run, payload.site_health)
        keyword_rows = [keyword_row_to_dict(row) for row in payload.keyword_data]
        insert_keyword_data(conn, run_id, payload.keyword_data)
        project_context = payload.project.model_dump()

        page_count = 0
        task_count = 0
        page_dicts = [pg.model_dump() for pg in payload.pages]
        mark_sitewide_links(page_dicts)
        incoming_index = build_incoming_index(page_dicts)
        records: list[dict[str, Any]] = []
        for page, page_dict in zip(payload.pages, page_dicts):
            page_id = insert_page(conn, run_id, page_dict)
            visible_text = clean_text(page.visible_text) or clean_text(page.raw_html)
            raw_html = page.raw_html or ""
            insert_snapshot(conn, page_id, visible_text, raw_html)
            insert_links(conn, page_id, [LinkIn(**l) for l in page_dict.get("internal_links") or []])
            insert_images(conn, page_id, page.images)
            result = compute_and_insert_checks(
                conn, run_id, page_id, page_dict, visible_text, raw_html, keyword_rows, project_context,
                incoming_links=incoming_index.get(_norm_url(page_dict.get("url")), []),
            )
            task_count += result["tasks"]
            records.append({"page_id": page_id, "page": page_dict, "keyword": result["keyword"], "topic": result["topic"]})
            page_count += 1

        insert_link_evidence(conn, run_id, records)
        update_summary(conn, run_id)
        conn.commit()
    return run_id, page_count, task_count


@app.post("/ingest")
def ingest(payload: IngestPayload, request: Request) -> dict[str, Any]:
    run_id, page_count, task_count = _persist_payload(payload)
    base_url = public_base_url(request)
    return {
        "status": "ok",
        "run_db_id": run_id,
        "pages_stored": page_count,
        "tasks_created": task_count,
        "dashboard_url": f"{base_url}/runs/{run_id}",
    }


class CrawlRequest(BaseModel):
    project: ProjectIn
    run: RunIn | None = None
    keyword_data: list[KeywordRowIn] = Field(default_factory=list)
    max_pages: int = 200
    concurrency: int = 8
    pagespeed_api_key: str = ""
    pagespeed_sample: int = 5


def _create_crawl_run(req: "CrawlRequest", background_tasks: BackgroundTasks, owner_user_id: int | None = None,
                      keyword_file_name: str | None = None, keyword_file_bytes: bytes | None = None) -> int:
    """Create the project+run rows (incl. the audit-settings snapshot) and schedule the
    background full-site crawl. Shared by the n8n /crawl API and the dashboard form."""
    website = req.project.domain or req.project.name
    init_db(DB_PATH)
    run = req.run or RunIn()
    if not run.run_id:
        run.run_id = time.strftime("%Y%m%d%H%M%S")
    if not run.trigger_url:
        run.trigger_url = website
    run.crawl_limit = req.max_pages
    if not run.phases_completed:
        run.phases_completed = ["web_health", "page_health", "keyword", "readability"]
    run.status = "running"

    settings = {
        "website": website,
        "website_niche": req.project.website_niche,
        "website_type": req.project.website_type,
        "target_market": req.project.target_market,
        "target_language": req.project.target_language,
        "description": req.project.description,
        "concept": req.project.concept,
        "competitor_suggestions": req.project.competitor_suggestions,
        "keyword_suggestions": req.project.keyword_suggestions,
        "max_pages": req.max_pages,
        "pagespeed_enabled": bool(req.pagespeed_api_key),
        "keyword_file_name": keyword_file_name,
        "keyword_rows_count": len(req.keyword_data),
    }

    with connect(DB_PATH) as conn:
        project_id = upsert_project(conn, req.project, owner_user_id=owner_user_id)
        previous_run_id = get_previous_run_id(conn, project_id)
        run_id = create_run(conn, project_id, previous_run_id, run, None)
        insert_keyword_data(conn, run_id, req.keyword_data)
        conn.execute(
            "UPDATE runs SET settings_json = ?, keyword_file_name = ?, keyword_rows_count = ?, created_by_user_id = ?, keyword_file_blob = ? WHERE id = ?",
            (json.dumps(settings), keyword_file_name, len(req.keyword_data), owner_user_id,
             (memoryview(keyword_file_bytes) if keyword_file_bytes else None), run_id),
        )
        conn.commit()

    background_tasks.add_task(_run_crawl_job, run_id, req)
    return run_id


@app.post("/crawl")
async def crawl(req: CrawlRequest, request: Request, background_tasks: BackgroundTasks) -> dict[str, Any]:
    """Crawl an entire site, in the background, and produce a full run.

    Returns immediately with a run id so the caller (n8n) never times out. The crawl
    runs in the background and the dashboard fills in as it finishes. n8n only needs to
    POST {project, keyword_data, max_pages, pagespeed_api_key}.
    """
    run_id = _create_crawl_run(req, background_tasks)
    base_url = public_base_url(request)
    return {
        "status": "started",
        "run_db_id": run_id,
        "dashboard_url": f"{base_url}/runs/{run_id}",
        "message": "Full-site crawl started. Open the dashboard_url; pages appear as the crawl finishes.",
    }


async def _run_crawl_job(run_id: int, req: CrawlRequest) -> None:
    """Background worker: crawl the whole site and store it into an existing run."""
    website = req.project.domain or req.project.name
    try:
        pages_raw, site_meta = await crawl_site(
            website,
            max_pages=req.max_pages,
            concurrency=req.concurrency,
            pagespeed_api_key=req.pagespeed_api_key,
            pagespeed_sample=req.pagespeed_sample,
        )
        page_fields = set(PageIn.model_fields)
        health_fields = set(SiteHealthIn.model_fields)
        site_health = SiteHealthIn(**{k: v for k, v in site_meta.items() if k in health_fields})
        keyword_rows = [keyword_row_to_dict(r) for r in req.keyword_data]
        project_context = req.project.model_dump()

        incoming_index = build_incoming_index(pages_raw)
        with connect(DB_PATH) as conn:
            records: list[dict[str, Any]] = []
            for p in pages_raw:
                page = PageIn(**{k: v for k, v in p.items() if k in page_fields})
                page_dict = page.model_dump()
                page_id = insert_page(conn, run_id, page_dict)
                visible_text = clean_text(page.visible_text) or clean_text(page.raw_html)
                raw_html = page.raw_html or ""
                insert_snapshot(conn, page_id, visible_text, raw_html)
                insert_links(conn, page_id, page.internal_links)
                insert_images(conn, page_id, page.images)
                result = compute_and_insert_checks(
                    conn, run_id, page_id, page_dict, visible_text, raw_html, keyword_rows, project_context,
                    incoming_links=incoming_index.get(_norm_url(page_dict.get("url")), []),
                )
                records.append({"page_id": page_id, "page": page_dict, "keyword": result["keyword"], "topic": result["topic"]})
            insert_link_evidence(conn, run_id, records)
            update_summary(conn, run_id)
            conn.execute(
                "UPDATE runs SET status='complete', completed_at=?, site_health_json=? WHERE id=?",
                (time.strftime("%Y-%m-%dT%H:%M:%S"), json.dumps(site_health.model_dump()), run_id),
            )
            conn.commit()
    except Exception as exc:  # noqa: BLE001 - record failure on the run instead of crashing
        try:
            with connect(DB_PATH) as conn:
                conn.execute("UPDATE runs SET status=? WHERE id=?", (f"error: {str(exc)[:140]}", run_id))
                conn.commit()
        except Exception:
            pass


def keyword_row_to_dict(row: KeywordRowIn) -> dict[str, Any]:
    data = row.extra.copy()
    for key, value in row.model_dump(exclude={"extra"}).items():
        if value is not None:
            data[key] = value
    return data


def canonical_domain(domain: Any) -> str:
    """Canonical website identity: https + lowercase host, no www / port / path / slash.
    example-shop.ch, https://example-shop.ch/, https://www.example-shop.ch -> https://example-shop.ch"""
    d = str(domain or "").strip().lower()
    if not d:
        return ""
    if "//" not in d:
        d = "//" + d
    parsed = urlparse(d)
    host = (parsed.netloc or parsed.path).split("/")[0].split(":")[0]
    if host.startswith("www."):
        host = host[4:]
    return f"https://{host}" if host else ""


def upsert_project(conn, project: ProjectIn, owner_user_id: int | None = None) -> int:
    """Find-or-create a project by CANONICAL domain so the same site never duplicates
    (example-shop.ch / https://example-shop.ch/ / https://www.example-shop.ch are one project)."""
    canon = canonical_domain(project.domain)
    ctx = (
        project.website_niche, project.target_market, project.target_language,
        project.description, project.concept, project.website_type,
    )
    # Match against existing non-archived projects, normalizing legacy rows on the fly.
    match_id = None
    for r in conn.execute("SELECT id, domain, canonical_domain, archived FROM projects").fetchall():
        if r["archived"]:
            continue
        rc = r["canonical_domain"] or canonical_domain(r["domain"])
        if rc and rc == canon:
            match_id = int(r["id"])
            break
    if match_id is not None:
        conn.execute(
            """
            UPDATE projects SET name = ?, canonical_domain = ?, website_niche = ?, target_market = ?,
                   target_language = ?, description = ?, concept = ?, website_type = ?,
                   owner_user_id = COALESCE(?, owner_user_id)
            WHERE id = ?
            """,
            (project.name, canon, *ctx, owner_user_id, match_id),
        )
        return match_id
    return insert_returning_id(
        conn,
        """
        INSERT INTO projects (name, domain, canonical_domain, owner_user_id, website_niche, target_market,
                              target_language, description, concept, website_type)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (project.name, canon or project.domain, canon, owner_user_id, *ctx),
    )


def get_previous_run_id(conn, project_id: int) -> int | None:
    """Most recent COMPLETED run for this project (so comparison never links to a
    still-running or errored run, which would leave Previous/Change empty)."""
    row = conn.execute(
        """
        SELECT r.id FROM runs r
        WHERE r.project_id = ? AND r.status = 'complete'
          AND EXISTS (SELECT 1 FROM pages p WHERE p.run_id = r.id)
        ORDER BY r.id DESC LIMIT 1
        """,
        (project_id,),
    ).fetchone()
    return int(row["id"]) if row else None


def create_run(conn, project_id: int, previous_run_id: int | None, run: RunIn, site_health: SiteHealthIn | None = None) -> int:
    return insert_returning_id(
        conn,
        """
        INSERT INTO runs (
            external_run_id, project_id, started_at, completed_at, crawl_limit,
            max_iterations, trigger_url, status, phases_completed, site_health_json, previous_run_id,
            calculation_version
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run.run_id,
            project_id,
            run.started_at,
            run.completed_at,
            run.crawl_limit,
            run.max_iterations,
            run.trigger_url,
            run.status,
            json.dumps(run.phases_completed),
            json.dumps(site_health.model_dump()) if site_health else None,
            previous_run_id,
            CALCULATION_VERSION,
        ),
    )


def insert_keyword_data(conn, run_id: int, rows: list[KeywordRowIn]) -> None:
    for row in rows:
        conn.execute(
            """
            INSERT INTO keyword_data (
                run_id, keyword, country, language, monthly_search_volume,
                trend_3_month, yoy_trend, competition, bid_range, category_target, source
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                row.keyword,
                row.country,
                row.language,
                row.monthly_search_volume,
                row.trend_3_month,
                row.yoy_trend,
                row.competition,
                row.bid_range,
                row.category_target,
                row.source,
            ),
        )


def insert_page(conn, run_id: int, page: dict[str, Any]) -> int:
    visible_text = clean_text(page.get("visible_text")) or clean_text(page.get("raw_html"))
    raw_html = page.get("raw_html") or ""
    return insert_returning_id(
        conn,
        """
        INSERT INTO pages (
            run_id, url, page_type, crawl_status, http_status, is_indexable,
            word_count, raw_html_length, text_length, title, meta_description, h1
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            page.get("url"),
            page.get("page_type"),
            page.get("crawl_status"),
            page.get("http_status"),
            1 if page.get("is_indexable") else 0,
            len(meaningful_words(visible_text)),
            len(raw_html),
            len(visible_text),
            page.get("title"),
            page.get("meta_description"),
            page.get("h1"),
        ),
    )


def insert_snapshot(conn, page_id: int, visible_text: str, raw_html: str) -> None:
    conn.execute(
        "INSERT INTO page_snapshots (page_id, content_hash, visible_text, raw_html) VALUES (?, ?, ?, ?)",
        (page_id, content_hash(raw_html, visible_text), visible_text, raw_html),
    )


def insert_links(conn, page_id: int, links: list[LinkIn]) -> None:
    for link in links:
        conn.execute(
            "INSERT INTO internal_links (page_id, target_url, anchor_text, is_internal, anchor_context, in_content) VALUES (?, ?, ?, ?, ?, ?)",
            (page_id, link.target_url, link.anchor_text, 1 if link.is_internal else 0,
             link.anchor_context, 1 if link.in_content else 0),
        )


def insert_images(conn, page_id: int, images: list[ImageIn]) -> None:
    for image in images:
        conn.execute(
            "INSERT INTO images (page_id, src, alt, title) VALUES (?, ?, ?, ?)",
            (page_id, image.src, image.alt, image.title),
        )


def insert_link_evidence(conn, run_id: int, records: list[dict[str, Any]]) -> None:
    """Second pass after all pages of a run are inserted: store one evidence row per
    content link, twice — once for the SOURCE page (Outgoing, scored against the source
    page's keyword) and once for the TARGET page (Incoming, scored against the target
    page's keyword). records = [{page_id, page, keyword, topic}, ...]."""
    by_url = {_norm_url(r["page"].get("url")): r for r in records}

    def _store(owner: dict[str, Any], direction: str, source: dict[str, Any] | None, target: dict[str, Any] | None,
               source_url: str, target_url: str, link: dict[str, Any]) -> None:
        verdict = score_anchor(
            str(link.get("anchor_text") or ""), str(link.get("anchor_context") or ""),
            owner["keyword"], owner["topic"],
        )
        conn.execute(
            """
            INSERT INTO internal_link_evidence (
                run_id, page_id, direction, source_page_id, target_page_id, source_url,
                target_url, anchor_text, anchor_context, keyword, match_type, score,
                status, recommendation, boilerplate_excluded
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                run_id, owner["page_id"], direction,
                source["page_id"] if source else None,
                target["page_id"] if target else None,
                source_url, target_url,
                link.get("anchor_text"), link.get("anchor_context"),
                owner["keyword"] or None,
                verdict["match_type"], verdict["score"], verdict["status"], verdict["recommendation"],
            ),
        )

    per_page_cap = 150
    stored: dict[int, int] = {}
    for rec in records:
        source_url = str(rec["page"].get("url") or "")
        for link in content_links(rec["page"]):
            target_url = str(link.get("target_url") or "")
            target_rec = by_url.get(_norm_url(target_url))
            if target_rec is rec:
                continue
            if stored.get(rec["page_id"], 0) < per_page_cap:
                _store(rec, "Outgoing", rec, target_rec, source_url, target_url, link)
                stored[rec["page_id"]] = stored.get(rec["page_id"], 0) + 1
            if target_rec and stored.get(target_rec["page_id"], 0) < per_page_cap:
                _store(target_rec, "Incoming", rec, target_rec, source_url, target_url, link)
                stored[target_rec["page_id"]] = stored.get(target_rec["page_id"], 0) + 1


def as_number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value).replace("%", "").replace(",", ".").strip())
    except ValueError:
        return None


def status_for_lcp(value: float | None) -> str:
    if value is None:
        return "Skipped / Not Available"
    if value <= 2.5:
        return "Healthy"
    if value <= 4.0:
        return "Needs Work"
    return "Critical"


def status_for_tbt(value: float | None) -> str:
    if value is None:
        return "Skipped / Not Available"
    if value <= 200:
        return "Healthy"
    if value <= 600:
        return "Needs Work"
    return "Critical"


def status_for_cls(value: float | None) -> str:
    if value is None:
        return "Skipped / Not Available"
    if value <= 0.1:
        return "Healthy"
    if value <= 0.25:
        return "Needs Work"
    return "Critical"


def status_for_performance(value: float | None) -> str:
    if value is None:
        return "Skipped / Not Available"
    if value >= 90:
        return "Healthy"
    if value >= 50:
        return "Needs Work"
    return "Critical"


def metric_label(value: float | None, unit: str = "") -> str:
    if value is None:
        return "Skipped / Not Available"
    if unit == "%":
        return f"{round(value, 1)}%"
    if unit:
        return f"{round(value, 3)}{unit}"
    return str(round(value, 3))


def page_http_status(page: dict[str, Any]) -> int | None:
    value = page.get("http_status")
    return int(value) if value is not None and str(value).isdigit() else None


def page_is_redirect(page: dict[str, Any]) -> bool:
    status = page_http_status(page)
    return bool(page.get("is_redirect")) or bool(status and 300 <= status < 400)


def page_is_broken(page: dict[str, Any]) -> bool:
    status = page_http_status(page)
    return bool(page.get("is_broken")) or bool(status and status >= 400)


def _norm_url(u: Any) -> str:
    """Normalize a URL for matching link targets to page URLs."""
    s = str(u or "").split("#")[0].split("?")[0].strip().lower()
    if len(s) > 1 and s.endswith("/"):
        s = s[:-1]
    return s


def content_links(page: dict[str, Any]) -> list[dict[str, Any]]:
    """Internal links that live in real page content (boilerplate/nav/footer excluded)."""
    return [
        l for l in (page.get("internal_links") or [])
        if l.get("is_internal", True) and l.get("in_content", True)
    ]


def build_incoming_index(pages: Any) -> dict[str, list[dict[str, Any]]]:
    """Map each page URL -> incoming CONTENT links {from, anchor, context} across the run.
    Header/footer/nav/menu links are excluded — only content-body links count."""
    index: dict[str, list[dict[str, Any]]] = {}
    for pg in pages:
        src = pg.get("url")
        for link in content_links(pg):
            target = _norm_url(link.get("target_url"))
            if not target or target == _norm_url(src):
                continue
            index.setdefault(target, []).append({
                "from": src,
                "anchor": link.get("anchor_text"),
                "context": link.get("anchor_context"),
            })
    return index


def internal_anchor_check(page: dict[str, Any], keyword: str, incoming: list[dict[str, Any]] | None = None, topic: str = "") -> tuple[str, str, str]:
    """Content-link evidence summary against the CURRENT keyword.

    Counts only content-body links (boilerplate excluded). Flags isolated pages
    (no incoming content links), generic anchors, and over-optimized exact anchors.
    The full per-link table lives in the Internal Link Evidence section."""
    incoming = incoming or []
    out_content = content_links(page)
    out_count = len(out_content)
    in_count = len(incoming)
    in_anchors = [str(i.get("anchor") or "").strip() for i in incoming]
    out_anchors = [str(l.get("anchor_text") or "").strip() for l in out_content]

    has_kw = bool(keyword) and keyword not in ("Not Available", "Keyword Gap")
    scored_in = [score_anchor(a, str(i.get("context") or ""), keyword if has_kw else "", topic) for a, i in zip(in_anchors, incoming)]
    supporting = [a for a, s in zip(in_anchors, scored_in) if s["match_type"] in ("Exact keyword match", "Partial keyword match")]
    exact_in = [s for s in scored_in if s["match_type"] == "Exact keyword match"]
    generic_out = [a for a in out_anchors if a and score_anchor(a, "", "", "")["match_type"] == "Generic anchor"]
    examples = [a for a in dict.fromkeys(supporting) if a][:3] or [a for a in dict.fromkeys(in_anchors) if a][:3]

    detail = f"{in_count} incoming content link(s) point to this page; {out_count} outgoing content link(s) on this page (header/footer/navigation excluded)."
    if has_kw:
        detail += f" {len(supporting)} anchor(s) support the current keyword “{keyword}”."
    if examples:
        detail += " Examples: " + ", ".join(f"“{a}”" for a in examples) + "."
    if generic_out:
        detail += f" {len(generic_out)} outgoing anchor(s) are generic (e.g. “{generic_out[0]}”)."

    if in_count == 0:
        return (
            "Critical",
            detail + " No content-body internal links point to this page — it may be isolated from the main content structure.",
            f"Add 2–4 internal links from related content pages using descriptive anchors close to “{keyword or 'the page topic'}”.",
        )
    if not has_kw:
        return "Needs Work", detail, "Assign a clear focus keyword, then align internal anchor text to it."
    if not supporting:
        return "Needs Work", detail, f"Add internal links from related pages whose anchor text includes “{keyword}”, and replace generic anchors with descriptive ones."
    if in_count >= 5 and len(exact_in) / max(1, in_count) > 0.8:
        return "Needs Work", detail + " Most incoming anchors repeat the exact keyword.", f"Keep anchors natural — vary the wording instead of repeating “{keyword}” in every link."
    rec = "Keep anchors natural and descriptive."
    if generic_out:
        rec = "Replace generic anchors like " + f"“{generic_out[0]}”" + " with descriptive anchors; otherwise keep anchors natural."
    return "Healthy", detail, rec


def text_relevance_check(visible_text: str, page: dict[str, Any], project_context: dict[str, Any], keyword: str = "") -> tuple[str, str, str]:
    word_total = len(meaningful_words(visible_text))
    if word_total == 0:
        return "Skipped / Not Available", "No visible page text was available for relevance checking.", "Ensure the page returns crawlable text so relevance can be checked."
    context_parts: list[str] = []
    for key in ["website_niche", "target_market", "target_language", "description", "concept", "website_type"]:
        value = project_context.get(key)
        if value:
            context_parts.append(str(value))
    for key in ["keyword_suggestions", "competitor_suggestions"]:
        values = project_context.get(key) or []
        if isinstance(values, list):
            context_parts.extend(str(value) for value in values)
    expected = set(meaningful_words(" ".join(context_parts)))
    if keyword and keyword not in ("Not Available", "Keyword Gap"):
        expected |= set(meaningful_words(keyword))
    page_terms = set(meaningful_words(visible_text + " " + str(page.get("title") or "") + " " + str(page.get("h1") or "")))
    matched = sorted(expected & page_terms)
    missing = sorted(expected - page_terms)
    lang = str(project_context.get("target_language") or "").strip()

    detail = f"Matched {len(matched)} expected term(s)"
    detail += (": " + ", ".join(matched[:8]) + "." if matched else " from the business input.")
    if missing:
        detail += " Missing expected terms: " + ", ".join(missing[:6]) + "."
    if lang:
        detail += f" Target language: {lang}."

    kw_ok = (not keyword) or keyword in ("Not Available", "Keyword Gap") or bool(set(meaningful_words(keyword)) & page_terms)
    if len(matched) >= 2 and kw_ok:
        return "Healthy", detail, "Keep content aligned with the website niche, market, language, description, concept, and current keyword."
    return "Needs Work", detail, "Add page copy that clearly matches the business input (niche, market, language, concept) and the current keyword."


def compute_and_insert_checks(conn, run_id: int, page_id: int, page: dict[str, Any], visible_text: str, raw_html: str, keyword_rows: list[dict[str, Any]], project_context: dict[str, Any], incoming_links: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    created_tasks = 0
    checks = []

    status = page_http_status(page)
    indexable = bool(page.get("is_indexable"))
    if page_is_broken(page):
        crawl_status = "Broken"
        crawl_detail = f"HTTP {status or 'Not Available'} returned for this page."
        crawl_rec = "Fix broken page status before continuing SEO optimization."
    elif page_is_redirect(page):
        crawl_status = "Redirect"
        crawl_detail = f"HTTP {status or 'Redirect'} redirect detected. Target: {page.get('redirect_target') or 'Not Available'}."
        crawl_rec = "Confirm redirect is intentional and update internal links to the final destination."
    elif not indexable:
        crawl_status = "Not Indexable"
        crawl_detail = f"HTTP {status or 'Not Available'}; indexable: No."
        crawl_rec = "Review noindex, canonical, robots, and sitemap settings for this page."
    else:
        crawl_status = "Healthy"
        crawl_detail = f"HTTP {status or 'Not Available'}; indexable: Yes."
        crawl_rec = "No page-health blocker found."
    checks.append(("page_crawlability_indexability", None, crawl_status, crawl_detail, crawl_rec))

    if page_is_broken(page):
        http_status = "Broken"
        http_detail = f"Broken response detected: HTTP {status or 'Not Available'}."
        http_rec = "Fix the broken URL or redirect it to the correct live page."
    elif page_is_redirect(page):
        http_status = "Redirect"
        http_detail = f"Redirect detected: HTTP {status or 'Not Available'}."
        http_rec = "Confirm the redirect is intentional and avoid linking internally to redirected URLs."
    else:
        http_status = "Healthy"
        http_detail = f"No redirect or broken status detected. HTTP {status or 'Not Available'}."
        http_rec = "No HTTP error action needed for this page."
    checks.append(("page_http_errors", None, http_status, http_detail, http_rec))

    lcp = as_number(page.get("lcp_seconds"))
    tbt = as_number(page.get("tbt_ms"))
    cls = as_number(page.get("cls"))
    performance = as_number(page.get("performance_score"))
    checks.extend(
        [
            ("page_core_web_vitals_lcp", lcp, status_for_lcp(lcp), f"LCP is {metric_label(lcp, 's')}.", "Improve image loading, server response time, and above-the-fold rendering."),
            ("page_core_web_vitals_tbt", tbt, status_for_tbt(tbt), f"TBT is {metric_label(tbt, 'ms')}.", "Reduce JavaScript blocking time and defer non-critical scripts."),
            ("page_core_web_vitals_cls", cls, status_for_cls(cls), f"CLS is {metric_label(cls)}.", "Reserve image/media space and avoid layout shifts during page load."),
            ("page_performance_speed", performance, status_for_performance(performance), f"Mobile performance score is {metric_label(performance, '%')}.", "Improve images, JavaScript, CSS, caching, and server response time."),
        ]
    )

    read_score = flesch_score(visible_text)
    checks.append(("readability_score", read_score, readability_status(read_score), f"Flesch Reading Ease score is {read_score if read_score is not None else 'Not Available'}.", "Shorten long sentences and improve scannability where needed."))

    ratio = text_html_ratio(visible_text, raw_html)
    checks.append(("text_html_ratio", ratio, status_from_ratio(ratio), f"Text to HTML ratio is {ratio if ratio is not None else 'Not Available'}%.", "Reduce unnecessary markup or add useful visible content where appropriate."))

    schema_check_status, schema_detail, schema_rec = schema_status(raw_html, page)
    checks.append(("rich_snippets", None, schema_check_status, schema_detail, schema_rec))

    mobile_check_status, mobile_detail, mobile_rec = mobile_status(raw_html, page)
    checks.append(("mobile_friendliness", None, mobile_check_status, mobile_detail, mobile_rec))

    keyword_pick = select_keyword(
        page | {"visible_text": visible_text},
        keyword_rows,
        str(project_context.get("target_market") or ""),
        str(project_context.get("target_language") or ""),
    )
    topic = str(keyword_pick.get("topic") or "")
    _topic_label = {"broad_jewelry": "jewelry", "care": "care/cleaning"}.get(topic, topic)
    topic_descriptor = f"this {_topic_label} page" if (topic and topic != "general") else "this page"
    current_keyword = str(keyword_pick["current_keyword"])
    has_better = bool(keyword_pick.get("has_better"))
    better_keyword = keyword_pick.get("better_keyword")
    better_volume = keyword_pick.get("better_volume")
    final_keyword = str(keyword_pick["final_keyword"])
    confidence = str(keyword_pick.get("current_confidence") or "Low")

    # 1) Detected / recommended primary keyword (evidence-based, phrase-aware)
    if current_keyword and current_keyword != "Not Available":
        cur_status = "Healthy" if confidence in ("High", "Medium") else "Needs Work"
        cur_detail = (f"Detected primary keyword: “{current_keyword}”. "
                      f"Evidence: {keyword_pick['current_evidence']}. Confidence: {confidence}.")
    else:
        cur_status = "Needs Work"
        cur_detail = "No clear focus keyword could be detected from the URL, title, H1, or body text."
    checks.append((
        "current_optimized_keyword", None, cur_status, cur_detail,
        f"Recommended primary keyword: “{final_keyword}”. Use one clear target keyword across the title, H1, "
        "meta description, body copy, anchors, and image text.",
    ))

    # 2) Better keyword suggestion (only real uploaded keywords; otherwise keep current)
    if has_better:
        vol_txt = f" and has {better_volume} monthly searches" if better_volume else ""
        better_status = "Needs Work"
        better_detail = f"Recommended keyword: {better_keyword}, because it matches {topic_descriptor}{vol_txt}."
        better_rec = f"Optimize this page for “{better_keyword}” in the title, H1, body, anchors, and image text."
    else:
        better_status = "Healthy"
        if keyword_rows:
            better_detail = "Current keyword appears relevant. No better keyword was found in the uploaded keyword data. Keep this keyword."
        else:
            better_detail = "Current keyword appears relevant. No keyword data was uploaded to compare against. Keep this keyword."
        better_rec = "Keep the current keyword. Add keyword research later if you want volume-backed alternatives."
    checks.append(("better_keyword_suggestion", None, better_status, better_detail, better_rec))

    # Checks 3-6 are judged against the CURRENT optimized keyword (what the page is
    # actually built for) — NOT the advisory "better keyword" suggestion.
    analysis_keyword = current_keyword if (current_keyword and current_keyword != "Not Available") else ""
    kw_display = analysis_keyword or "the page's keyword"

    # 3) Keyword density on the CURRENT keyword
    density = keyword_density(visible_text, analysis_keyword)
    low_text_warning = ""
    if density["word_count"] and density["word_count"] < 50:
        low_text_warning = " Only a small amount of page text was available, so this is approximate."
    if not analysis_keyword or density["occurrences"] is None or not density["word_count"]:
        density_status = "Skipped / Not Available"
        density_detail = "Keyword density was skipped (no clear current keyword, or no readable text on this page)."
    else:
        if density.get("match_type") == "token_coverage":
            density_detail = (
                f"The exact phrase “{analysis_keyword}” was not found, but its terms appear "
                f"{density['occurrences']} time(s) in {density['word_count']} meaningful words.{low_text_warning}"
            )
        else:
            density_detail = f"“{analysis_keyword}” appears {density['occurrences']} time(s) in {density['word_count']} meaningful words.{low_text_warning}"
        density_status = "Healthy" if (density["density"] is not None and 0.5 <= density["density"] <= 2.5) else "Needs Work"
    checks.append(("keyword_density", density["density"], density_status, density_detail, f"Use “{kw_display}” naturally in headings, opening copy, body text, anchors, and image text."))

    # 4) Internal linking / anchors vs the CURRENT keyword (content links only)
    anchor_status, anchor_detail, anchor_rec = internal_anchor_check(page, analysis_keyword, incoming_links, topic)
    checks.append(("internal_linking_anchors", None, anchor_status, anchor_detail, anchor_rec))

    # 5) Image alt / title vs the CURRENT keyword
    imgs = page.get("images") or []
    img_total = len(imgs)
    missing_alt = sum(1 for im in imgs if not str(im.get("alt") or "").strip())
    kw_tokens = set(meaningful_words(analysis_keyword)) if analysis_keyword else set()
    kw_imgs = 0
    examples: list[str] = []
    for im in imgs:
        alt_title = (str(im.get("alt") or "") + " " + str(im.get("title") or "")).strip()
        if kw_tokens and kw_tokens & set(meaningful_words(alt_title)):
            kw_imgs += 1
        alt_val = str(im.get("alt") or "").strip()
        if alt_val and len(examples) < 3:
            examples.append(alt_val[:60])
    if img_total == 0:
        image_status = "Skipped / Not Available"
        image_detail = "No images were found on this page."
        image_rec = "No image action needed for this page."
    else:
        image_detail = f"{img_total} image(s) checked; {missing_alt} missing alt text."
        if analysis_keyword:
            image_detail += f" {kw_imgs} image(s) mention the current keyword “{analysis_keyword}” in alt/title."
        if examples:
            image_detail += " Example alt text: " + "; ".join(f"“{e}”" for e in examples) + "."
        image_status = "Healthy" if missing_alt == 0 else "Needs Work"
        image_rec = (f"Add descriptive alt text to the {missing_alt} image(s) missing it" if missing_alt else "Alt text coverage looks complete")
        image_rec += (f"; include “{analysis_keyword}” only where it accurately describes the image." if analysis_keyword else ".")
    checks.append(("image_alt_title", None, image_status, image_detail, image_rec))

    # 6) Text relevance to the business input AND the current keyword
    relevance_status, relevance_detail, relevance_rec = text_relevance_check(visible_text, page, project_context, analysis_keyword)
    checks.append(("text_relevance_input", None, relevance_status, relevance_detail, relevance_rec))

    for check_type, score, status, detail, recommendation in checks:
        previous_value, change = previous_check(conn, run_id, page.get("url"), check_type, score, status)
        conn.execute(
            """
            INSERT INTO checks (
                page_id, run_id, check_type, score_numeric, score_label, status,
                detail, recommendation, previous_value, change_direction,
                calculation_version
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                page_id,
                run_id,
                check_type,
                score,
                str(score) if score is not None else "Not Available",
                status,
                detail,
                recommendation,
                previous_value,
                change,
                CALCULATION_VERSION,
            ),
        )
        if status in {"Needs Work", "Critical", "Keyword Gap", "Not Indexable", "Broken", "Redirect"}:
            priority = "High" if status == "Critical" else "Medium"
            conn.execute(
                """
                INSERT INTO tasks (
                    page_id, run_id, check_type, priority, issue, what_found,
                    why_it_matters, recommendation, status, done, verification_needed
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Open', 'No', 1)
                """,
                (
                    page_id,
                    run_id,
                    check_type,
                    priority,
                    status,
                    detail,
                    "This affects SEO quality and director-facing report confidence.",
                    recommendation,
                ),
            )
            created_tasks += 1
    return {"tasks": created_tasks, "keyword": analysis_keyword, "topic": topic}


# Direction of "better" for numeric checks, so a change is labelled correctly
# (e.g. a LOWER LCP is an improvement, a HIGHER readability score is an improvement).
_HIGHER_IS_BETTER = {"readability_score", "keyword_density", "text_html_ratio", "page_performance_speed"}
_LOWER_IS_BETTER = {"page_core_web_vitals_lcp", "page_core_web_vitals_tbt", "page_core_web_vitals_cls"}


def _health_rank(status: Any) -> int | None:
    """Health order for comparison: Critical(0) < Needs Work(1) < Healthy(2).
    Returns None for Skipped / Not Available (not meaningfully comparable)."""
    s = str(status or "").strip()
    if s in ("Critical", "Broken"):
        return 0
    if s in ("Needs Work", "Keyword Gap", "Not Indexable", "Redirect"):
        return 1
    if s == "Healthy":
        return 2
    return None


def previous_check(conn, run_id: int, url: str | None, check_type: str, score: float | None, status: str | None = None) -> tuple[str, str]:
    """Compare this check to the same check on the previous COMPLETED run for the site.
    Returns (previous_value_to_display, change_label). Works for numeric checks
    (direction-aware) and status-only checks (severity-based)."""
    row = conn.execute("SELECT previous_run_id FROM runs WHERE id = ?", (run_id,)).fetchone()
    previous_run_id = row["previous_run_id"] if row else None
    if not previous_run_id or not url:
        return "Not Available", "First run"
    prev = conn.execute(
        """
        SELECT c.score_numeric, c.status, c.score_label
        FROM checks c
        JOIN pages p ON p.id = c.page_id
        WHERE p.run_id = ? AND p.url = ? AND c.check_type = ?
        LIMIT 1
        """,
        (previous_run_id, url, check_type),
    ).fetchone()
    if not prev:
        return "Not Available", "New"
    prev_score = prev["score_numeric"]
    prev_status = prev["status"]
    prev_label = prev["score_label"]
    prev_display = prev_label if (prev_label and prev_label != "Not Available") else (
        str(prev_score) if prev_score is not None else (prev_status or "Not Available")
    )

    # Numeric, direction-aware comparison when both runs have a real number.
    if score is not None and prev_score is not None and (check_type in _HIGHER_IS_BETTER or check_type in _LOWER_IS_BETTER):
        delta = round(score - prev_score, 2)
        if delta == 0:
            return prev_display, "Same"
        improved = (delta > 0) if check_type in _HIGHER_IS_BETTER else (delta < 0)
        return prev_display, f"{'Improved' if improved else 'Declined'} by {abs(delta)}"

    # Otherwise compare by health (Critical < Needs Work < Healthy; higher is better).
    pr = _health_rank(prev_status)
    cr = _health_rank(status)
    if pr is None or cr is None:  # Skipped / Not Available on either side
        return prev_display, "Same" if str(prev_status) == str(status) else "Not comparable"
    if cr > pr:
        return prev_display, "Resolved" if str(status) == "Healthy" else "Improved"
    if cr < pr:
        return prev_display, "New issue" if str(prev_status) == "Healthy" else "Declined"
    return prev_display, "Same"


def update_summary(conn, run_id: int) -> None:
    rows = conn.execute("SELECT status, check_type, score_numeric FROM checks WHERE run_id = ?", (run_id,)).fetchall()
    healthy = sum(1 for row in rows if row["status"] == "Healthy")
    needs = sum(1 for row in rows if row["status"] == "Needs Work")
    critical = sum(1 for row in rows if row["status"] == "Critical")
    open_tasks = conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE run_id = ? AND status = 'Open'", (run_id,)).fetchone()["c"]
    pages = conn.execute("SELECT COUNT(*) AS c FROM pages WHERE run_id = ?", (run_id,)).fetchone()["c"]
    read_scores = [row["score_numeric"] for row in rows if row["check_type"] == "readability_score" and row["score_numeric"] is not None]
    ratios = [row["score_numeric"] for row in rows if row["check_type"] == "text_html_ratio" and row["score_numeric"] is not None]
    mobile_critical = sum(1 for row in rows if row["check_type"] == "mobile_friendliness" and row["status"] == "Critical")
    rich_missing = sum(1 for row in rows if row["check_type"] == "rich_snippets" and row["status"] != "Healthy")
    conn.execute(
        """
        INSERT INTO run_summary (
            run_id, total_pages, healthy_count, needs_work_count, critical_count,
            open_tasks, avg_readability_score, avg_text_html_ratio,
            mobile_critical_pages, rich_snippet_missing_pages
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(run_id) DO UPDATE SET
            total_pages=excluded.total_pages,
            healthy_count=excluded.healthy_count,
            needs_work_count=excluded.needs_work_count,
            critical_count=excluded.critical_count,
            open_tasks=excluded.open_tasks,
            avg_readability_score=excluded.avg_readability_score,
            avg_text_html_ratio=excluded.avg_text_html_ratio,
            mobile_critical_pages=excluded.mobile_critical_pages,
            rich_snippet_missing_pages=excluded.rich_snippet_missing_pages
        """,
        (
            run_id,
            pages,
            healthy,
            needs,
            critical,
            open_tasks,
            round(sum(read_scores) / len(read_scores), 1) if read_scores else None,
            round(sum(ratios) / len(ratios), 2) if ratios else None,
            mobile_critical,
            rich_missing,
        ),
    )


CHECK_LABELS = {
    "site_crawlability_indexability": "Crawlability / Indexability",
    "site_http_errors": "HTTP Errors",
    "site_core_web_vitals_lcp": "Core Web Vitals - LCP",
    "site_core_web_vitals_tbt": "Core Web Vitals - TBT",
    "site_core_web_vitals_cls": "Core Web Vitals - CLS",
    "site_performance_speed": "Site Performance - Speed Score",
    "site_robots_txt": "robots.txt",
    "site_server_behavior": ".htaccess / Server Behavior",
    "site_proper_404": "Proper 404 Page",
    "page_crawlability_indexability": "Crawlability / Indexability",
    "page_http_errors": "HTTP Errors",
    "page_core_web_vitals_lcp": "Core Web Vitals - LCP",
    "page_core_web_vitals_tbt": "Core Web Vitals - TBT",
    "page_core_web_vitals_cls": "Core Web Vitals - CLS",
    "page_performance_speed": "Site Performance - Speed Score",
    "current_optimized_keyword": "Current Optimized Keyword",
    "better_keyword_suggestion": "Better Keyword Suggestion",
    "internal_linking_anchors": "Internal Linking / Anchors",
    "text_relevance_input": "Text Relevance to Input",
    "readability_score": "Readability %",
    "text_html_ratio": "Text to HTML Ratio",
    "rich_snippets": "Rich Snippets / Structured Data",
    "mobile_friendliness": "Mobile Friendliness",
    "keyword_density": "Keyword Density",
    "image_alt_title": "Image Alt / Title Target",
}


SECTION_MAP = {
    "page_crawlability_indexability": "Each Page Health",
    "page_http_errors": "Each Page Health",
    "page_core_web_vitals_lcp": "Each Page Health",
    "page_core_web_vitals_tbt": "Each Page Health",
    "page_core_web_vitals_cls": "Each Page Health",
    "page_performance_speed": "Each Page Health",
    "current_optimized_keyword": "Keyword Check",
    "better_keyword_suggestion": "Keyword Check",
    "keyword_density": "Keyword Check",
    "internal_linking_anchors": "Keyword Check",
    "image_alt_title": "Keyword Check",
    "text_relevance_input": "Keyword Check",
    "readability_score": "Readability",
    "text_html_ratio": "Readability",
    "rich_snippets": "Readability",
    "mobile_friendliness": "Readability",
}


def safe(value: Any) -> str:
    if value is None or value == "":
        return "Not Available"
    return escape(str(value))


def status_class(status: str | None) -> str:
    return safe(status).replace(" ", "").replace("/", "")


_SEVERITY_ORDER = {
    "Critical": 0, "Broken": 0,
    "Needs Work": 1, "Keyword Gap": 1, "Not Indexable": 1, "Redirect": 1,
    "Healthy": 2,
}


def severity_rank(status: Any) -> int:
    """Rank for "problems first" ordering: Critical → Needs Work → Healthy → Skipped."""
    return _SEVERITY_ORDER.get(str(status or "").strip(), 3)


def priority_rank(priority: Any) -> int:
    return {"High": 0, "Critical": 0, "Medium": 1, "Needs Work": 1, "Low": 2}.get(str(priority or "").strip(), 3)


def priority_rank_tag(priority: Any) -> str:
    p = str(priority or "").strip().lower()
    if p in ("high", "critical"):
        return "high"
    if p in ("low",):
        return "low"
    return "medium"


TASK_FILTERS = [("all", "All"), ("open", "Open"), ("done", "Done"), ("high", "High"), ("medium", "Medium"), ("low", "Low")]


def filter_tag(status: Any) -> str:
    """Normalize a status into one of 4 filter buckets: critical / needswork / healthy / skipped."""
    sc = status_class(status).lower()
    if sc in ("broken",):
        return "critical"
    if sc in ("keywordgap", "notindexable", "redirect"):
        return "needswork"
    if sc in ("skippednotavailable", "notavailable", ""):
        return "skipped"
    return sc  # critical, needswork, healthy


STATUS_FILTERS = [("all", "All"), ("critical", "Critical"), ("needswork", "Needs Work"), ("healthy", "Healthy"), ("skipped", "Skipped")]


def filter_bar(table_id: str, options: list[tuple[str, str]]) -> str:
    """Render lightweight client-side filter chips for a table (id must match the table)."""
    buttons = "".join(
        f"<button class='{'active' if i == 0 else ''}' data-v='{val}' onclick=\"flt('{table_id}','{val}')\">{escape(label)}</button>"
        for i, (val, label) in enumerate(options)
    )
    return f"<div class='fbar' id='{table_id}-bar'>{buttons}</div>"


def check_label(check_type: str | None) -> str:
    return CHECK_LABELS.get(str(check_type or ""), safe(check_type))


def phase_status(statuses: list[str]) -> str:
    if any(status in {"Critical", "Broken"} for status in statuses):
        return "Critical"
    if any(status in {"Needs Work", "Keyword Gap", "Not Indexable", "Redirect"} for status in statuses):
        return "Needs Work"
    if any(status == "Healthy" for status in statuses):
        return "Healthy"
    return "Not Available"


def parse_site_health(run: dict[str, Any]) -> dict[str, Any]:
    raw = run.get("site_health_json")
    if not raw:
        return {}
    try:
        return json.loads(raw) or {}
    except json.JSONDecodeError:
        return {}


def average_check_score(checks: list[dict[str, Any]], check_type: str) -> float | None:
    values = [row["score_numeric"] for row in checks if row.get("check_type") == check_type and row.get("score_numeric") is not None]
    if not values:
        return None
    return round(sum(values) / len(values), 2)


def build_website_health_rows(run: dict[str, Any], pages: list[dict[str, Any]], checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    site = parse_site_health(run)
    total_pages = int(site.get("crawled_pages") or len(pages) or 0)
    indexable_pages = int(site.get("indexable_pages") or sum(1 for page in pages if page.get("is_indexable")) or 0)
    noindex_pages = int(site.get("noindex_pages") or max(0, total_pages - indexable_pages))
    redirects = int(site.get("redirects_count") or sum(1 for page in pages if page.get("http_status") and 300 <= int(page["http_status"]) < 400))
    broken = int(site.get("broken_pages_count") or sum(1 for page in pages if page.get("http_status") and int(page["http_status"]) >= 400))
    affected = site.get("affected_urls") or [
        str(page.get("url"))
        for page in pages
        if page.get("http_status") and (int(page["http_status"]) >= 300)
    ][:10]

    crawl_status = "Critical" if total_pages == 0 else ("Needs Work" if noindex_pages else "Healthy")
    http_status = "Critical" if broken else ("Needs Work" if redirects else "Healthy")

    lcp = as_number(site.get("lcp_seconds"))
    if lcp is None:
        lcp = average_check_score(checks, "page_core_web_vitals_lcp")
    tbt = as_number(site.get("tbt_ms"))
    if tbt is None:
        tbt = average_check_score(checks, "page_core_web_vitals_tbt")
    cls = as_number(site.get("cls"))
    if cls is None:
        cls = average_check_score(checks, "page_core_web_vitals_cls")
    performance = as_number(site.get("performance_score"))
    if performance is None:
        performance = average_check_score(checks, "page_performance_speed")

    robots_exists = site.get("robots_txt_exists")
    if robots_exists is None:
        robots_status = "Skipped / Not Available"
        robots_detail = "robots.txt evidence was not provided by n8n."
        robots_rec = "Send robots.txt summary from n8n so the dashboard can report blocked and allowed patterns."
    else:
        robots_status = "Healthy" if robots_exists else "Needs Work"
        robots_detail = site.get("robots_summary") or ("robots.txt exists." if robots_exists else "robots.txt could not be verified.")
        robots_rec = site.get("robots_recommendation") or "Keep technical/admin/cart-action URLs blocked and public SEO pages crawlable."

    server_detail = site.get("server_behavior_summary") or f"Direct .htaccess access is not available remotely. Server behavior inferred from HTTP statuses: {redirects} redirects, {broken} broken responses."
    server_rec = site.get("server_behavior_recommendation") or ("Review redirects/server rules for affected URLs." if redirects or broken else "No unexpected server behavior found in the sampled pages.")

    # Proper 404 — prefer the backend probe result (computed during the crawl).
    code_404 = site.get("proper_404_status_code")
    if site.get("proper_404_status"):
        status_404 = site["proper_404_status"]
        detail_404 = site.get("proper_404_detail") or f"Test URL returned HTTP {code_404}."
        rec_404 = site.get("proper_404_recommendation") or "Ensure missing pages return HTTP 404 or 410."
    elif code_404 in (404, 410):
        status_404 = "Healthy"
        detail_404 = f"Test URL returned HTTP {code_404}, so missing pages are handled correctly."
        rec_404 = "No action needed — missing pages return a proper 404/410."
    elif code_404 is None:
        status_404 = "Skipped / Not Available"
        detail_404 = "The Proper 404 test has not been run for this audit (older run). Re-crawl to calculate it."
        rec_404 = "Run a new audit so the backend can probe a missing URL."
    elif 300 <= int(code_404) < 400:
        status_404 = "Needs Work"
        detail_404 = f"Test URL redirected with HTTP {code_404} instead of returning 404."
        rec_404 = "Confirm missing URLs return a real 404 page."
    elif int(code_404) == 200:
        status_404 = "Needs Work"
        detail_404 = "Test URL returned HTTP 200, which may indicate a soft 404."
        rec_404 = "Configure missing URLs to return HTTP 404."
    else:
        status_404 = "Needs Work"
        detail_404 = f"Test URL returned HTTP {code_404}."
        rec_404 = "Review missing-page server behavior."

    return [
        {
            "check_type": "site_crawlability_indexability",
            "status": crawl_status,
            "score_label": "100%" if crawl_status == "Healthy" else "Needs Work",
            "detail": f"{total_pages} pages crawled. {indexable_pages} pages appear indexable. {noindex_pages} pages contain noindex or are not indexable.",
            "recommendation": "No major crawlability blocker found." if crawl_status == "Healthy" else "Review noindex, robots, canonical, and sitemap settings.",
            "previous_value": "Not Available",
            "change_direction": "First run",
        },
        {
            "check_type": "site_http_errors",
            "status": http_status,
            "score_label": "100%" if http_status == "Healthy" else "Needs Work",
            "detail": f"{redirects} redirects and {broken} broken pages found in the sampled crawl.",
            "recommendation": "No HTTP error action needed." if http_status == "Healthy" else "Fix broken URLs and update internal links that point to redirects.",
            "previous_value": "Not Available",
            "change_direction": "First run",
        },
        {
            "check_type": "site_core_web_vitals_lcp",
            "status": status_for_lcp(lcp),
            "score_label": metric_label(lcp, "s"),
            "detail": f"Average or sampled LCP is {metric_label(lcp, 's')}.",
            "recommendation": "No major LCP issue found." if status_for_lcp(lcp) == "Healthy" else "Improve image loading, server response time, and above-the-fold rendering.",
            "previous_value": "Not Available",
            "change_direction": "First run",
        },
        {
            "check_type": "site_core_web_vitals_tbt",
            "status": status_for_tbt(tbt),
            "score_label": metric_label(tbt, "ms"),
            "detail": f"Average or sampled TBT is {metric_label(tbt, 'ms')}.",
            "recommendation": "No major blocking-time issue found." if status_for_tbt(tbt) == "Healthy" else "Reduce JavaScript blocking time and defer non-critical scripts.",
            "previous_value": "Not Available",
            "change_direction": "First run",
        },
        {
            "check_type": "site_core_web_vitals_cls",
            "status": status_for_cls(cls),
            "score_label": metric_label(cls),
            "detail": f"Average or sampled CLS is {metric_label(cls)}.",
            "recommendation": "No major layout shift issue found." if status_for_cls(cls) == "Healthy" else "Reserve image/media space and avoid layout shifts during page load.",
            "previous_value": "Not Available",
            "change_direction": "First run",
        },
        {
            "check_type": "site_performance_speed",
            "status": status_for_performance(performance),
            "score_label": metric_label(performance, "%"),
            "detail": f"Average or sampled mobile performance score is {metric_label(performance, '%')}.",
            "recommendation": "Mobile performance is strong." if status_for_performance(performance) == "Healthy" else "Improve images, JavaScript, CSS, caching, and server response time.",
            "previous_value": "Not Available",
            "change_direction": "First run",
        },
        {
            "check_type": "site_robots_txt",
            "status": robots_status,
            "score_label": "100%" if robots_status == "Healthy" else "Not Available",
            "detail": robots_detail,
            "recommendation": robots_rec,
            "previous_value": "Not Available",
            "change_direction": "First run",
        },
        {
            "check_type": "site_server_behavior",
            "status": "Needs Work" if redirects or broken else "Healthy",
            "score_label": "100%" if not redirects and not broken else "Needs Work",
            "detail": server_detail,
            "recommendation": server_rec,
            "previous_value": "Not Available",
            "change_direction": "First run",
        },
        {
            "check_type": "site_proper_404",
            "status": status_404,
            "score_label": "100%" if status_404 == "Healthy" else "Not Available",
            "detail": detail_404,
            "recommendation": rec_404,
            "previous_value": "Not Available",
            "change_direction": "First run",
        },
    ]


def html_page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(
        f"""
        <!doctype html>
        <html>
        <head>
          <meta charset="utf-8">
          <meta name="viewport" content="width=device-width, initial-scale=1">
          <title>{title}</title>
          <style>
            body {{ font-family: -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; margin: 0; color: #1f2430; background: #eef1f6; }}
            header {{ background: linear-gradient(90deg,#0f1220,#1b2138); color: #fff; padding: 14px 28px; display: flex; justify-content: space-between; align-items: center; box-shadow: 0 1px 4px rgba(0,0,0,.2); }}
            header strong {{ font-size: 16px; letter-spacing: .2px; }}
            header nav a {{ color: #c7d0e0; margin-left: 18px; text-decoration: none; font-size: 14px; }}
            header nav a:hover {{ color: #fff; }}
            main {{ padding: 24px 28px 56px; max-width: 1180px; margin: 0 auto; }}
            h1 {{ margin: 0 0 8px; font-size: 24px; }}
            h2 {{ margin-top: 28px; }}
            h3 {{ margin: 0 0 10px; font-size: 16px; }}
            table {{ border-collapse: collapse; width: 100%; background: #fff; box-shadow: 0 1px 3px rgba(16,24,40,.08); }}
            th, td {{ border-bottom: 1px solid #eceef2; padding: 10px 12px; vertical-align: top; text-align: left; font-size: 14px; }}
            tr:hover td {{ background: #f7f9fc; }}
            th {{ background: #2b3450; color: #fff; position: sticky; top: 0; z-index: 2; font-weight: 600; white-space: nowrap; }}
            a {{ color: #2563eb; }}
            .page-head {{ display: flex; justify-content: space-between; align-items: center; gap: 16px; margin: 8px 0 16px; }}
            .page-head h1 {{ margin: 0; }}
            .report-head {{ margin: 6px 0 20px; }}
            .report-title {{ font-size: 30px; margin: 0 0 4px; letter-spacing: -.3px; }}
            .report-head .muted a {{ color: #2563eb; text-decoration: none; }}
            .report-head .muted a:hover {{ text-decoration: underline; }}
            .btn {{ display: inline-block; background: #0b57d0; color: #fff; padding: 9px 16px; border-radius: 6px; text-decoration: none; font-size: 14px; font-weight: 600; }}
            .btn:hover {{ background: #0944a8; }}
            .btn.secondary {{ background: #fff; color: #0b57d0; border: 1px solid #0b57d0; }}
            .btn.small {{ padding: 5px 10px; font-size: 12px; }}
            td.actions {{ white-space: nowrap; }}
            .evlink {{ display: inline-block; margin-top: 4px; font-weight: 600; white-space: nowrap; }}
            .fld {{ display: flex; flex-direction: column; margin: 10px 0; }}
            .fld > span {{ font-size: 13px; color: #444; margin-bottom: 4px; }}
            .fld input, .fld textarea {{ padding: 9px; border: 1px solid #ccc; border-radius: 6px; font-size: 14px; font-family: inherit; }}
            .grid2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 0 16px; }}
            @media (max-width: 640px) {{ .grid2 {{ grid-template-columns: 1fr; }} }}
            .cards {{ display: grid; grid-template-columns: repeat(4, minmax(180px, 1fr)); gap: 14px; margin: 20px 0; }}
            .card {{ background: #fff; border: 1px solid #e6e9ef; border-radius: 12px; padding: 16px; min-height: 92px; box-shadow: 0 1px 3px rgba(16,24,40,.06); }}
            .card strong {{ display: block; font-size: 14px; color: #5b6472; margin-bottom: 8px; }}
            .kpi {{ font-size: 24px; font-weight: 700; }}
            .section {{ background: #fff; border: 1px solid #e6e9ef; border-radius: 12px; padding: 18px; margin: 18px 0; box-shadow: 0 1px 3px rgba(16,24,40,.06); }}
            .section-header {{ display: flex; justify-content: space-between; gap: 16px; align-items: baseline; margin-bottom: 12px; }}
            .pill {{ display: inline-block; padding: 3px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; background: #eef1f6; color: #3a4253; }}
            .Healthy {{ background: #e9f6ee; }}
            .NeedsWork, .Needs\\ Work {{ background: #fef6e3; }}
            .Critical {{ background: #fdebea; }}
            .KeywordGap, .NotIndexable, .Redirect, .Broken {{ background: #fef6e3; }}
            .NotAvailable, .SkippedNotAvailable {{ background: #f1f3f6; }}
            .pill.Healthy {{ background: #e3f4e7; color: #1f7a3d; }}
            .pill.NeedsWork, .pill.Needs\\ Work, .pill.KeywordGap, .pill.NotIndexable, .pill.Redirect, .pill.Broken {{ background: #fef3d6; color: #95630a; }}
            .pill.Critical {{ background: #fde2e1; color: #b3261e; }}
            .pill.NotAvailable, .pill.SkippedNotAvailable {{ background: #edeff3; color: #5b6472; }}
            .muted {{ color: #666; }}
            .small {{ font-size: 13px; }}
            .fbar {{ margin: 8px 0; }}
            .fbar button {{ padding: 5px 12px; margin: 0 6px 6px 0; border: 1px solid #d4d9e2; background: #fff; cursor: pointer; border-radius: 999px; font-size: 12px; color: #3a4253; }}
            .fbar button:hover {{ background: #f3f5f9; }}
            .fbar button.active {{ background: #2563eb; color: #fff; border-color: #2563eb; }}
            th[data-col] {{ cursor: pointer; user-select: none; }}
            th[data-col]:hover {{ background: #36406a; }}
            .arr {{ opacity: 0.55; font-size: 11px; }}
            .tree {{ background: white; border: 1px solid #ddd; padding: 14px 18px; margin: 18px 0; }}
            .tree > summary {{ cursor: pointer; font-weight: 700; font-size: 15px; list-style: none; }}
            .tree > summary::-webkit-details-marker {{ display: none; }}
            .tree > summary::before {{ content: '\\25B8 '; }}
            .tree[open] > summary::before {{ content: '\\25BE '; }}
            .tree ul {{ list-style: none; margin: 8px 0 0; padding-left: 14px; }}
            .tree li {{ margin: 4px 0; border-left: 1px solid #e3e3e3; padding-left: 12px; }}
            .tree a {{ text-decoration: none; }}
            .tree a:hover {{ text-decoration: underline; }}
            .tree .cnt {{ color: #666; font-size: 12px; }}
            /* Phase 6.0 — wide tables scroll inside their card, never the whole page */
            .tablewrap {{ overflow-x: auto; max-width: 100%; -webkit-overflow-scrolling: touch; border: 1px solid #eceef2; border-radius: 8px; }}
            .tablewrap table {{ min-width: 680px; box-shadow: none; }}
            .report-actions {{ display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0 2px; }}
            .report-meta {{ display: flex; flex-wrap: wrap; gap: 4px 14px; align-items: center; color: #5b6472; font-size: 13px; margin: 4px 0 0; }}
            .report-meta .pill {{ font-size: 11px; }}
            .fbar button.active {{ background: #0b57d0; border-color: #0b57d0; color: #fff; }}
            @media (max-width: 720px) {{ .cards {{ grid-template-columns: repeat(2, minmax(140px, 1fr)); }} }}
            /* Phase 6.4 — SaaS polish (additive overrides; render/CSS only) */
            body {{ line-height: 1.5; }}
            main {{ padding: 26px 32px 64px; }}
            h1 {{ font-size: 26px; letter-spacing: -.3px; }}
            .section {{ padding: 20px 22px; margin: 16px 0; border-radius: 14px; border-color: #e8ebf1; }}
            .section-header {{ align-items: center; margin-bottom: 14px; padding-bottom: 11px; border-bottom: 1px solid #f0f2f6; }}
            .section-header h3 {{ font-size: 15px; font-weight: 700; color: #1f2430; }}
            .card {{ min-height: auto; padding: 14px 16px; border-radius: 12px; border-color: #e8ebf1; transition: box-shadow .15s ease, transform .15s ease; }}
            .card:hover {{ box-shadow: 0 4px 12px rgba(16,24,40,.10); transform: translateY(-1px); }}
            .card strong {{ font-size: 12px; text-transform: uppercase; letter-spacing: .4px; color: #6b7480; margin-bottom: 6px; }}
            .kpi {{ font-size: 22px; line-height: 1.2; }}
            .cards {{ gap: 12px; margin: 16px 0; }}
            .btn {{ border-radius: 8px; transition: background .15s ease, box-shadow .15s ease, border-color .15s ease; box-shadow: 0 1px 2px rgba(11,87,208,.18); }}
            .btn:hover {{ box-shadow: 0 3px 8px rgba(11,87,208,.28); }}
            .btn.secondary {{ box-shadow: none; }}
            .btn.secondary:hover {{ background: #f3f7ff; }}
            .pill {{ padding: 3px 11px; font-size: 11.5px; letter-spacing: .2px; }}
            .fbar {{ display: flex; flex-wrap: wrap; gap: 6px; margin: 10px 0 12px; }}
            .fbar button {{ margin: 0; padding: 6px 13px; transition: background .12s ease, color .12s ease, border-color .12s ease; }}
            .fbar button .chipcnt {{ display: inline-block; min-width: 16px; padding: 0 5px; margin-left: 5px; border-radius: 999px; background: rgba(16,24,40,.08); font-size: 11px; font-weight: 600; }}
            .fbar button.active .chipcnt {{ background: rgba(255,255,255,.28); }}
            .report-title {{ font-size: 28px; }}
            .report-meta {{ gap: 6px 12px; }}
            .report-actions {{ margin-top: 12px; }}
            .muted {{ color: #6b7480; }}
            th {{ background: #29324a; font-size: 12.5px; letter-spacing: .2px; }}
            td {{ font-size: 13.5px; }}
            a {{ transition: color .12s ease; }}
            .empty-note {{ background: #f7f9fc; border: 1px dashed #d9deea; border-radius: 10px; padding: 16px 18px; color: #5b6472; }}
          </style>
        </head>
        <body><header><strong>SEO Dashboard</strong><nav><a href="/">Home</a><a href="/logout">Logout</a></nav></header><main>{body}</main>
        <script>
        // --- lightweight client-side filtering (chips) -----------------------
        function flt(id, val) {{
          var t = document.getElementById(id); if (!t) return;
          var rows = t.querySelectorAll('tr.frow');
          for (var i = 0; i < rows.length; i++) {{
            var tags = ' ' + (rows[i].getAttribute('data-f') || '') + ' ';
            rows[i].style.display = (val === 'all' || tags.indexOf(' ' + val + ' ') >= 0) ? '' : 'none';
          }}
          var bar = document.getElementById(id + '-bar');
          if (bar) {{ var bs = bar.querySelectorAll('button'); for (var j = 0; j < bs.length; j++) {{ bs[j].className = (bs[j].getAttribute('data-v') === val) ? 'active' : ''; }} }}
        }}
        // --- generic column sorting for EVERY table --------------------------
        // Severity order: Critical -> Needs Work -> Healthy -> Skipped/Not Available.
        var SEV = {{ 'critical':0, 'broken':0, 'needs work':1, 'keyword gap':1, 'not indexable':1, 'redirect':1, 'healthy':2, 'skipped / not available':3, 'not available':3, 'skipped':3 }};
        // Priority order: High -> Medium -> Low.
        var PRI = {{ 'high':0, 'critical':0, 'medium':1, 'needs work':1, 'low':2 }};
        function _rank(map, v) {{ var k = (v || '').toLowerCase().trim(); return (k in map) ? map[k] : 99; }}
        function _num(v) {{ var n = parseFloat(String(v).replace(/[^0-9.\\-]/g, '')); return isNaN(n) ? null : n; }}
        function _headerCells(table) {{
          for (var i = 0; i < table.rows.length; i++) {{
            if (table.rows[i].cells[0] && table.rows[i].cells[0].tagName === 'TH') return table.rows[i].cells;
          }}
          return null;
        }}
        function _dataRows(table) {{
          return Array.prototype.slice.call(table.rows).filter(function(r) {{ return r.cells.length && r.cells[0].tagName === 'TD'; }});
        }}
        function _detect(vals) {{
          var ne = vals.filter(function(v) {{ return v !== ''; }});
          if (!ne.length) return 'text';
          if (ne.every(function(v) {{ return v.toLowerCase().trim() in SEV; }})) return 'sev';
          if (ne.every(function(v) {{ return v.toLowerCase().trim() in PRI; }})) return 'pri';
          var dates = ne.filter(function(v) {{ return /^\\d{{4}}-\\d{{2}}-\\d{{2}}/.test(v.trim()); }}).length;
          if (dates / ne.length >= 0.6) return 'date';
          var nums = ne.filter(function(v) {{ return _num(v) !== null; }}).length;
          if (nums / ne.length >= 0.6) return 'num';
          return 'text';
        }}
        function sortBy(table, col, th) {{
          var rows = _dataRows(table);
          if (!rows.length) return;
          var vals = rows.map(function(r) {{ return (r.cells[col] ? r.cells[col].innerText : '').trim(); }});
          var type = th.getAttribute('data-type') || _detect(vals);
          var dir = (table.getAttribute('data-sc') === String(col) && table.getAttribute('data-sd') === 'asc') ? 'desc' : 'asc';
          var mul = (dir === 'asc') ? 1 : -1;
          rows.sort(function(a, b) {{
            var x = (a.cells[col] ? a.cells[col].innerText : '').trim();
            var y = (b.cells[col] ? b.cells[col].innerText : '').trim();
            var r;
            if (type === 'sev') r = _rank(SEV, x) - _rank(SEV, y);
            else if (type === 'pri') r = _rank(PRI, x) - _rank(PRI, y);
            else if (type === 'num') {{ var nx = _num(x), ny = _num(y); nx = (nx === null ? -Infinity : nx); ny = (ny === null ? -Infinity : ny); r = nx - ny; }}
            else if (type === 'date') {{ r = (Date.parse(x.replace(' ', 'T')) || 0) - (Date.parse(y.replace(' ', 'T')) || 0); }}
            else r = x.localeCompare(y, undefined, {{ numeric: true }});
            return r === 0 ? 0 : r * mul;
          }});
          var parent = rows[0].parentNode;
          rows.forEach(function(r) {{ parent.appendChild(r); }});
          table.setAttribute('data-sc', String(col)); table.setAttribute('data-sd', dir);
          var hc = _headerCells(table);
          if (hc) {{ for (var i = 0; i < hc.length; i++) {{ var a = hc[i].querySelector('.arr'); if (a) a.textContent = (i === col) ? (dir === 'asc' ? ' ▲' : ' ▼') : ' ⇅'; }} }}
        }}
        function initSort() {{
          var tables = document.querySelectorAll('table');
          for (var t = 0; t < tables.length; t++) {{
            (function(table) {{
              var hc = _headerCells(table);
              if (!hc) return;
              for (var i = 0; i < hc.length; i++) {{
                (function(th, idx) {{
                  if (th.querySelector('.arr')) return;
                  th.setAttribute('data-col', idx);
                  var span = document.createElement('span'); span.className = 'arr'; span.textContent = ' ⇅'; th.appendChild(span);
                  th.addEventListener('click', function() {{ sortBy(table, idx, th); }});
                }})(hc[i], i);
              }}
            }})(tables[t]);
          }}
        }}
        // --- deep-link filter: /runs/{{id}}/tasks#high pre-applies a chip filter
        function applyHashFilter() {{
          var h = (location.hash || '').replace('#', '');
          if (!h) return;
          var b = document.querySelector(".fbar button[data-v='" + h + "']");
          if (b) b.click();
        }}
        document.addEventListener('DOMContentLoaded', function() {{ initSort(); applyHashFilter(); }});
        </script>
        </body></html>
        """
    )


def _project_health(latest: dict[str, Any] | None) -> str:
    """Derive a health pill from the latest run's summary counts / status."""
    if not latest:
        return "Pending"
    status = str(latest.get("status") or "")
    if status.startswith("running"):
        return "Running"
    if status.startswith("error"):
        return "Critical"
    if (latest.get("critical_count") or 0) > 0:
        return "Critical"
    if (latest.get("needs_work_count") or 0) > 0:
        return "Needs Work"
    if latest.get("total_pages"):
        return "Healthy"
    return "Pending"


@app.get("/", response_class=HTMLResponse)
def home(archived: int = 0):
    init_db(DB_PATH)
    show_archived = bool(archived)
    with connect(DB_PATH) as conn:
        where = "archived = 1" if show_archived else "(archived IS NULL OR archived = 0)"
        projects = rows_to_dicts(conn.execute(
            f"SELECT id, name, domain, owner_user_id FROM projects WHERE {where} ORDER BY id DESC"
        ).fetchall())
        archived_count = conn.execute("SELECT COUNT(*) AS c FROM projects WHERE archived = 1").fetchone()["c"]
        runs = rows_to_dicts(conn.execute(
            """
            SELECT r.id, r.project_id, r.status, r.created_at,
                   s.total_pages, s.open_tasks, s.healthy_count, s.needs_work_count, s.critical_count, s.avg_readability_score
            FROM runs r LEFT JOIN run_summary s ON s.run_id = r.id
            ORDER BY r.id DESC
            """
        ).fetchall())

    runs_by_project: dict[int, list[dict[str, Any]]] = {}
    for r in runs:
        runs_by_project.setdefault(r["project_id"], []).append(r)

    project_rows = ""
    for p in projects:
        prs = runs_by_project.get(p["id"], [])
        latest = prs[0] if prs else None
        health = _project_health(latest)
        last_date = safe(latest["created_at"]) if latest else "<span class='muted'>Never</span>"
        open_tasks = latest.get("open_tasks") if latest else None
        pages = latest.get("total_pages") if latest else None
        readability = latest.get("avg_readability_score") if latest else None
        project_rows += (
            f"<tr class='frow' data-f='{filter_tag(health)}'>"
            f"<td><a href='/projects/{p['id']}'><strong>{safe(site_name(p['domain']))}</strong></a></td>"
            f"<td><span class='pill {status_class(health)}'>{safe(health)}</span></td>"
            f"<td>{last_date}</td>"
            f"<td>{safe(pages if pages is not None else 0)}</td>"
            f"<td>{safe(open_tasks if open_tasks is not None else 0)}</td>"
            f"<td>{safe(readability if readability is not None else 'Not Available')}</td>"
            f"<td class='actions'><a class='btn small secondary' href='/projects/{p['id']}'>Open</a> "
            + (
                f"<form method='post' action='/projects/{p['id']}/unarchive' style='display:inline'>"
                f"<button class='btn small' type='submit'>Restore</button></form>"
                if show_archived else
                f"<a class='btn small' href='/audits/new?project_id={p['id']}'>Re-crawl</a> "
                f"<form method='post' action='/projects/{p['id']}/archive' style='display:inline' "
                f"onsubmit=\"return confirm('Archive {escape(site_name(p['domain']))}? It will be hidden from the list (runs are kept).')\">"
                f"<button class='btn small secondary' type='submit'>Archive</button></form>"
            )
            + "</td></tr>"
        )
    if not projects:
        empty = "No archived websites." if show_archived else "No websites yet. Click “New Audit” to crawl your first site."
        project_rows = f"<tr><td colspan='7' class='muted'>{empty}</td></tr>"

    archived_link = (
        f"<p class='muted'><a href='/'>← Active websites</a></p>" if show_archived
        else (f"<p class='muted'><a href='/?archived=1'>View archived websites ({archived_count})</a></p>" if archived_count else "")
    )
    body = f"""
    <div class='page-head'>
      <h1>{'Archived websites' if show_archived else 'Websites'}</h1>
      <a class='btn' href='/audits/new'>+ New Audit</a>
    </div>
    {archived_link}
    {filter_bar('projects', STATUS_FILTERS)}
    <table id='projects'><tr><th>Website</th><th>Health</th><th>Last crawl</th><th>Pages</th><th>Open Tasks</th><th>Avg Readability</th><th>Actions</th></tr>{project_rows}</table>
    """
    return html_page("Archived websites" if show_archived else "Websites", body)


@app.get("/projects/{project_id}", response_class=HTMLResponse)
def project_detail(project_id: int):
    with connect(DB_PATH) as conn:
        project = row_to_dict(conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone())
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        runs = rows_to_dicts(conn.execute(
            """
            SELECT r.id, r.status, r.created_at, r.trigger_url,
                   s.total_pages, s.open_tasks, s.healthy_count, s.needs_work_count, s.critical_count, s.avg_readability_score
            FROM runs r LEFT JOIN run_summary s ON s.run_id = r.id
            WHERE r.project_id = ? ORDER BY r.id DESC
            """,
            (project_id,),
        ).fetchall())
        recurring_block = project_recurring_block(conn, project_id)
        connections_block = project_connections_block(conn, project_id)

    def info(label: str, value: Any) -> str:
        return f"<div class='card'><strong>{escape(label)}</strong><span class='kpi' style='font-size:16px'>{safe(value or 'Not set')}</span></div>"

    latest = runs[0] if runs else None
    latest_health = _project_health(latest)

    if latest:
        latest_summary = f"""
        <div class='section'>
          <div class='section-header'><h3>Latest audit</h3>
            <span class='pill {status_class(latest_health)}'>{safe(latest_health)}</span></div>
          <div class='cards'>
            {info('Crawled', latest['created_at'])}
            {info('Pages', latest.get('total_pages') or 0)}
            {info('Open tasks', latest.get('open_tasks') or 0)}
            {info('Avg readability', latest.get('avg_readability_score') if latest.get('avg_readability_score') is not None else 'Not Available')}
          </div>
          <p>
            <a class='btn' href='/runs/{latest['id']}'>Open latest report</a>
            <a class='btn secondary' href='/runs/{latest['id']}/settings'>View audit settings</a>
            <a class='btn secondary' href='/runs/{latest['id']}/settings.pdf'>Download Audit Setup PDF</a>
          </p>
        </div>
        """
    else:
        latest_summary = "<div class='section'><p class='muted'>No audits yet for this website — run the first one.</p></div>"

    history_rows = "".join(
        f"<tr class='frow' data-f='{filter_tag(_project_health(r))}'>"
        f"<td><a href='/runs/{r['id']}'>Run {r['id']}</a></td><td>{safe(r['created_at'])}</td>"
        f"<td><span class='pill {status_class(_project_health(r))}'>{safe(_project_health(r))}</span></td>"
        f"<td>{safe(r.get('total_pages') or 0)}</td><td>{safe(r.get('open_tasks') or 0)}</td>"
        f"<td>{safe(r.get('avg_readability_score') if r.get('avg_readability_score') is not None else 'Not Available')}</td>"
        f"<td><a href='/runs/{r['id']}/settings'>Settings</a></td></tr>"
        for r in runs
    )

    archived = bool(project.get("archived"))
    archived_badge = " <span class='pill NeedsWork'>Archived</span>" if archived else ""
    if archived:
        lifecycle = (
            f"<form method='post' action='/projects/{project_id}/unarchive' style='display:inline'>"
            f"<button class='btn small secondary' type='submit'>Restore</button></form> "
        )
    else:
        lifecycle = (
            f"<form method='post' action='/projects/{project_id}/archive' style='display:inline' "
            f"onsubmit=\"return confirm('Archive this website? It is hidden from the list; runs are kept.')\">"
            f"<button class='btn small secondary' type='submit'>Archive</button></form> "
        )
    lifecycle += (
        f"<a class='btn small secondary' href='/projects/{project_id}/delete' "
        f"style='border-color:#b3261e;color:#b3261e'>Delete…</a>"
    )

    body = f"""
    <div class='page-head'>
      <h1>{safe(site_name(project['domain']))}{archived_badge}</h1>
      <div>
        <a class='btn' href='/audits/new?project_id={project_id}'>↻ Re-crawl Website</a>
        <a class='btn secondary' href='/projects/{project_id}/recurring/new'>↺ Off-Page / Recurring SEO</a>
      </div>
    </div>
    <p class='muted'><a href='/'>← All websites</a> · <a href='{safe(project['domain'])}' target='_blank' rel='noopener'>{safe(project['domain'])}</a> · {lifecycle}</p>
    <div class='cards'>
      {info('Niche', project.get('website_niche'))}
      {info('Market', project.get('target_market'))}
      {info('Language', project.get('target_language'))}
      {info('Type', project.get('website_type'))}
    </div>
    {latest_summary}
    {connections_block}
    {recurring_block}
    <details class='tree'>
      <summary>Run history ({len(runs)})</summary>
      {filter_bar('pruns', STATUS_FILTERS)}
      <table id='pruns'><tr><th>Run</th><th>Date</th><th>Health</th><th>Pages</th><th>Open Tasks</th><th>Avg Readability</th><th>Setup</th></tr>{history_rows}</table>
    </details>
    """
    return html_page(safe(site_name(project["domain"])), body)


def _set_archived(project_id: int, value: int) -> None:
    with connect(DB_PATH) as conn:
        if not conn.execute("SELECT id FROM projects WHERE id = ?", (project_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Project not found")
        conn.execute("UPDATE projects SET archived = ? WHERE id = ?", (value, project_id))
        conn.commit()


@app.post("/projects/{project_id}/archive")
def project_archive(project_id: int):
    _set_archived(project_id, 1)
    return RedirectResponse("/", status_code=303)


@app.post("/projects/{project_id}/unarchive")
def project_unarchive(project_id: int):
    _set_archived(project_id, 0)
    return RedirectResponse(f"/projects/{project_id}", status_code=303)


@app.get("/projects/{project_id}/delete", response_class=HTMLResponse)
def project_delete_confirm(project_id: int, request: Request):
    with connect(DB_PATH) as conn:
        project = row_to_dict(conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone())
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        runs = conn.execute("SELECT COUNT(*) AS c FROM runs WHERE project_id = ?", (project_id,)).fetchone()["c"]
        tasks = conn.execute(
            "SELECT COUNT(*) AS c FROM tasks WHERE run_id IN (SELECT id FROM runs WHERE project_id = ?)",
            (project_id,),
        ).fetchone()["c"]
    user = getattr(request.state, "user", None)
    is_admin = bool(user and str(user.get("role")) == "admin")
    admin_note = "" if is_admin else "<p class='muted'>Only an admin can permanently delete. You can <strong>Archive</strong> instead to hide it.</p>"
    delete_btn = (
        f"<form method='post' action='/projects/{project_id}/delete'>"
        f"<button class='btn' type='submit' style='background:#b3261e'>Permanently delete this website and all {runs} run(s)</button></form>"
        if is_admin else ""
    )
    body = f"""
    <div class='page-head'><h1>Delete {safe(site_name(project['domain']))}?</h1></div>
    <div class='section'>
      <p>This permanently removes the website and <strong>all {runs} run(s)</strong>, their pages, checks, and {tasks} task(s). This cannot be undone.</p>
      <p>Prefer to keep the data? <form method='post' action='/projects/{project_id}/archive' style='display:inline'><button class='btn secondary' type='submit'>Archive instead</button></form></p>
      {admin_note}
      {delete_btn}
      <p style='margin-top:14px'><a href='/projects/{project_id}'>← Cancel</a></p>
    </div>
    """
    return html_page("Delete website", body)


@app.post("/projects/{project_id}/delete")
def project_delete(project_id: int, request: Request):
    user = getattr(request.state, "user", None)
    if not (user and str(user.get("role")) == "admin"):
        raise HTTPException(status_code=403, detail="Admin only")
    with connect(DB_PATH) as conn:
        if not conn.execute("SELECT id FROM projects WHERE id = ?", (project_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Project not found")
        run_ids = [r["id"] for r in conn.execute("SELECT id FROM runs WHERE project_id = ?", (project_id,)).fetchall()]
        page_ids = []
        if run_ids:
            qmarks = ",".join("?" * len(run_ids))
            page_ids = [r["id"] for r in conn.execute(f"SELECT id FROM pages WHERE run_id IN ({qmarks})", tuple(run_ids)).fetchall()]
        if page_ids:
            pq = ",".join("?" * len(page_ids))
            for tbl in ("page_snapshots", "internal_links", "images"):
                conn.execute(f"DELETE FROM {tbl} WHERE page_id IN ({pq})", tuple(page_ids))
        if run_ids:
            rq = ",".join("?" * len(run_ids))
            for tbl in ("internal_link_evidence", "checks", "tasks", "keyword_data", "run_summary", "pages"):
                conn.execute(f"DELETE FROM {tbl} WHERE run_id IN ({rq})", tuple(run_ids))
        conn.execute("DELETE FROM runs WHERE project_id = ?", (project_id,))
        conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        conn.commit()
    return RedirectResponse("/", status_code=303)


# --- New Audit (in-dashboard, triggers the Python crawler directly) ----------
_KW_KEYS = {
    "keyword": ["keyword", "keywords", "term", "query"],
    "monthly_search_volume": ["volume", "search volume", "monthly searches", "monthly_search_volume", "searches", "avg. monthly searches"],
    "country": ["country", "location", "geo", "market"],
    "language": ["language", "lang"],
    "category_target": ["category", "category_target", "group"],
}


def _kw_row_from_dict(d: dict[str, Any]) -> dict[str, Any] | None:
    low = {str(k).strip().lower(): v for k, v in d.items() if k}
    def pick(field):
        for alias in _KW_KEYS[field]:
            if alias in low and str(low[alias]).strip():
                return str(low[alias]).strip()
        return None
    keyword = pick("keyword")
    if not keyword:
        return None
    vol_raw = pick("monthly_search_volume")
    volume = None
    if vol_raw:
        digits = "".join(ch for ch in vol_raw if ch.isdigit())
        volume = int(digits) if digits else None
    return {
        "keyword": keyword, "monthly_search_volume": volume,
        "country": pick("country"), "language": pick("language"),
        "category_target": pick("category_target"), "source": "uploaded_file",
    }


def _parse_keyword_file(filename: str, content: bytes) -> list[dict[str, Any]]:
    name = (filename or "").lower()
    rows: list[dict[str, Any]] = []
    if name.endswith(".xlsx"):
        try:
            import openpyxl  # optional dependency

            wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            ws = wb.active
            header = None
            for r in ws.iter_rows(values_only=True):
                if header is None:
                    header = [str(c).strip() if c is not None else "" for c in r]
                    continue
                d = {header[i]: r[i] for i in range(min(len(header), len(r)))}
                kw = _kw_row_from_dict(d)
                if kw:
                    rows.append(kw)
        except Exception:
            return rows
        return rows
    # CSV / TSV / text
    try:
        text = content.decode("utf-8-sig", errors="replace")
    except Exception:
        text = content.decode("latin-1", errors="replace")
    sample = text[:4096]
    delim = "\t" if sample.count("\t") > sample.count(",") else ","
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    table = [r for r in reader if any(str(c).strip() for c in r)]
    if not table:
        return rows
    header = [c.strip().lower() for c in table[0]]
    looks_like_header = any(any(a in cell for a in sum(_KW_KEYS.values(), [])) for cell in header)
    if looks_like_header:
        for r in table[1:]:
            kw = _kw_row_from_dict({header[i]: r[i] for i in range(min(len(header), len(r)))})
            if kw:
                rows.append(kw)
    else:  # single column or "keyword, volume"
        for r in table:
            kw = _kw_row_from_dict({"keyword": r[0], "volume": r[1] if len(r) > 1 else None})
            if kw:
                rows.append(kw)
    return rows


def _parse_keyword_text(text: str) -> list[dict[str, Any]]:
    rows = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        kw = _kw_row_from_dict({"keyword": parts[0], "volume": parts[1] if len(parts) > 1 else None})
        if kw:
            rows.append(kw)
    return rows


def _split_list(value: str) -> list[str]:
    return [p.strip() for p in (value or "").replace("\n", ",").split(",") if p.strip()]


def audit_form_page(project: dict[str, Any] | None = None, error: str = "",
                    last_settings: dict[str, Any] | None = None, prev_kw_count: int = 0) -> str:
    p = project or {}
    s = last_settings or {}
    val = lambda k, d="": escape(str(p.get(k) or s.get(k) or d))  # noqa: E731
    err = f"<div class='err' style='background:#fdecea;color:#b3261e;padding:10px;border-radius:6px'>{escape(error)}</div>" if error else ""
    ps_note = "" if PAGESPEED_API_KEY else " <span class='muted'>(no PageSpeed key configured on server — will be skipped)</span>"
    is_recrawl = bool(p.get("id"))
    title = f"Re-crawl {escape(site_name(p.get('domain')))}" if is_recrawl else "New Audit"
    intro = "<p class='muted'>Settings from the last audit are pre-filled — review and start, or adjust first.</p>" if is_recrawl else ""
    competitors = escape(", ".join(s.get("competitor_suggestions") or []))
    kw_suggest = escape(", ".join(s.get("keyword_suggestions") or []))
    max_pages_v = escape(str(s.get("max_pages") or 1000))
    ps_checked = "checked" if s.get("pagespeed_enabled") else ""
    if prev_kw_count:
        kw_note = (
            f"<p class='muted'>📄 Previous keyword data available ({prev_kw_count} keywords"
            + (f" from “{escape(str(s.get('keyword_file_name')))}”" if s.get("keyword_file_name") else "")
            + ") — it is reused automatically unless you upload a new file or paste keywords.</p>"
        )
    else:
        kw_note = ""
    hidden_pid = f"<input type='hidden' name='project_id' value='{int(p['id'])}'>" if is_recrawl else ""
    return f"""
    <div class='page-head'><h1>{title}</h1><a class='btn secondary' href='{f"/projects/{int(p['id'])}" if is_recrawl else "/"}'>Cancel</a></div>
    {intro}
    {err}
    <form method='post' action='/audits/new' enctype='multipart/form-data' class='section' style='max-width:760px'>
      {hidden_pid}
      <label class='fld'><span>Website URL *</span>
        <input name='website' required placeholder='https://example.com' value='{val("domain")}'></label>
      <div class='grid2'>
        <label class='fld'><span>Niche</span><input name='website_niche' value='{val("website_niche")}' placeholder='jewelry'></label>
        <label class='fld'><span>Type</span><input name='website_type' value='{val("website_type","E-com")}'></label>
        <label class='fld'><span>Target market</span><input name='target_market' value='{val("target_market","Switzerland")}'></label>
        <label class='fld'><span>Target language</span><input name='target_language' value='{val("target_language","German")}'></label>
      </div>
      <label class='fld'><span>Description</span><input name='description' value='{val("description")}'></label>
      <label class='fld'><span>Concept</span><input name='concept' value='{val("concept")}'></label>
      <div class='grid2'>
        <label class='fld'><span>Competitor suggestions (comma separated)</span><input name='competitor_suggestions' value='{competitors}'></label>
        <label class='fld'><span>Keyword suggestions (comma separated)</span><input name='keyword_suggestions' value='{kw_suggest}'></label>
      </div>
      {kw_note}
      <label class='fld'><span>Keyword file (CSV or XLSX, optional)</span><input type='file' name='keyword_file' accept='.csv,.tsv,.txt,.xlsx'></label>
      <label class='fld'><span>…or paste keywords (one per line: <em>keyword, volume</em>)</span><textarea name='keyword_text' rows='3'></textarea></label>
      <div class='grid2'>
        <label class='fld'><span>Max pages</span><input name='max_pages' type='number' value='{max_pages_v}' min='1'></label>
        <label class='fld' style='flex-direction:row;align-items:center;gap:8px;margin-top:24px'>
          <input type='checkbox' name='run_pagespeed' value='1' style='width:auto' {ps_checked}> <span>Run PageSpeed (Core Web Vitals) — all pages, adds a few minutes{ps_note}</span></label>
      </div>
      <button class='btn' type='submit' style='margin-top:10px'>{'Run audit now' if is_recrawl else 'Start audit'}</button>
    </form>
    """


def _latest_run_settings(conn, project_id: int) -> tuple[dict[str, Any], int, int | None]:
    """(last settings dict, keyword row count, latest run id) for a project's newest run."""
    row = conn.execute(
        "SELECT id, settings_json, keyword_rows_count FROM runs WHERE project_id = ? ORDER BY id DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    if not row:
        return {}, 0, None
    r = row_to_dict(row) or {}
    try:
        settings = json.loads(r.get("settings_json") or "{}")
    except Exception:
        settings = {}
    return settings, int(r.get("keyword_rows_count") or 0), int(r["id"])


@app.get("/audits/new", response_class=HTMLResponse)
def new_audit_form(project_id: int | None = None):
    project, last_settings, prev_kw = None, {}, 0
    if project_id:
        with connect(DB_PATH) as conn:
            project = row_to_dict(conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone())
            if project:
                last_settings, prev_kw, _ = _latest_run_settings(conn, project_id)
                if not prev_kw:  # settings may predate the snapshot column — count directly
                    latest = conn.execute("SELECT id FROM runs WHERE project_id = ? ORDER BY id DESC LIMIT 1", (project_id,)).fetchone()
                    if latest:
                        prev_kw = conn.execute("SELECT COUNT(*) AS c FROM keyword_data WHERE run_id = ?", (latest["id"],)).fetchone()["c"]
    return html_page("New Audit", audit_form_page(project, last_settings=last_settings, prev_kw_count=prev_kw))


@app.post("/audits/new")
async def create_audit(
    request: Request,
    background_tasks: BackgroundTasks,
    website: str = Form(...),
    website_niche: str = Form(""),
    website_type: str = Form(""),
    target_market: str = Form(""),
    target_language: str = Form(""),
    description: str = Form(""),
    concept: str = Form(""),
    competitor_suggestions: str = Form(""),
    keyword_suggestions: str = Form(""),
    keyword_text: str = Form(""),
    max_pages: str = Form("1000"),
    run_pagespeed: str = Form(""),
    project_id: str = Form(""),
    keyword_file: UploadFile | None = File(None),
):
    site = website.strip()
    if not site:
        return HTMLResponse(html_page("New Audit", audit_form_page(error="Website URL is required.")).body, status_code=400)
    if not site.lower().startswith(("http://", "https://")):
        site = "https://" + site
    host = urlparse(site).hostname or site

    keyword_rows: list[dict[str, Any]] = []
    keyword_file_name: str | None = None
    keyword_file_bytes: bytes | None = None
    if keyword_file is not None and keyword_file.filename:
        try:
            keyword_file_bytes = await keyword_file.read()
            keyword_rows = _parse_keyword_file(keyword_file.filename, keyword_file_bytes)
            keyword_file_name = keyword_file.filename
        except Exception:
            keyword_rows = []
            keyword_file_bytes = None
    keyword_rows += _parse_keyword_text(keyword_text)

    # Re-crawl convenience: when no new keyword data is provided, reuse the previous
    # run's keyword rows (and remember which file they originally came from).
    if not keyword_rows and project_id.strip().isdigit():
        with connect(DB_PATH) as conn:
            settings, _, latest_run_id = _latest_run_settings(conn, int(project_id))
            if latest_run_id:
                prev = rows_to_dicts(conn.execute(
                    """SELECT keyword, country, language, monthly_search_volume, trend_3_month,
                              yoy_trend, competition, bid_range, category_target, source
                       FROM keyword_data WHERE run_id = ?""",
                    (latest_run_id,),
                ).fetchall())
                keyword_rows = [{k: v for k, v in r.items() if v is not None} for r in prev]
                keyword_file_name = settings.get("keyword_file_name") or ("previous run keywords" if keyword_rows else None)

    try:
        max_pages_n = max(1, int(max_pages))
    except (TypeError, ValueError):
        max_pages_n = 1000

    use_ps = str(run_pagespeed).strip() in ("1", "on", "true", "yes")
    req = CrawlRequest(
        project=ProjectIn(
            name=host, domain=site, website_niche=website_niche or None, target_market=target_market or None,
            target_language=target_language or None, description=description or None, concept=concept or None,
            website_type=website_type or None,
            competitor_suggestions=_split_list(competitor_suggestions),
            keyword_suggestions=_split_list(keyword_suggestions),
        ),
        keyword_data=[KeywordRowIn(**r) for r in keyword_rows],
        max_pages=max_pages_n,
        concurrency=10,
        pagespeed_api_key=(PAGESPEED_API_KEY if use_ps else ""),
        pagespeed_sample=0,  # 0 = run PageSpeed on ALL indexable pages (per-page Core Web Vitals)
    )
    user = getattr(request.state, "user", None)
    owner_id = int(user["id"]) if user else None
    run_id = _create_crawl_run(req, background_tasks, owner_user_id=owner_id,
                               keyword_file_name=keyword_file_name, keyword_file_bytes=keyword_file_bytes)
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


# --- Audit settings snapshot (view + PDF) -------------------------------------
def _load_run_settings(run_id: int) -> tuple[dict[str, Any], dict[str, Any], list[tuple[str, Any]], bool]:
    """(run, project, [(label, value), ...], keyword_file_available) for an audit snapshot."""
    with connect(DB_PATH) as conn:
        run = row_to_dict(conn.execute(
            "SELECT r.*, p.domain, p.id AS pid FROM runs r JOIN projects p ON p.id = r.project_id WHERE r.id = ?",
            (run_id,),
        ).fetchone())
        if not run:
            raise HTTPException(status_code=404, detail="Run not found")
        project = row_to_dict(conn.execute("SELECT * FROM projects WHERE id = ?", (run["pid"],)).fetchone()) or {}
        kw_count = run.get("keyword_rows_count")
        if kw_count is None:
            kw_count = conn.execute("SELECT COUNT(*) AS c FROM keyword_data WHERE run_id = ?", (run_id,)).fetchone()["c"]
        started_by = None
        if run.get("created_by_user_id"):
            u = auth.get_user_by_id(conn, int(run["created_by_user_id"]))
            started_by = (u.get("name") or u.get("email")) if u else None

    try:
        s = json.loads(run.get("settings_json") or "{}")
    except Exception:
        s = {}

    def pick(key: str) -> Any:  # snapshot first, then live project fields (older runs)
        return s.get(key) if s.get(key) not in (None, "", []) else project.get(key)

    kw_file_name = run.get("keyword_file_name") or s.get("keyword_file_name")
    has_file = run.get("keyword_file_blob") is not None
    file_avail = "Yes — downloadable" if has_file else ("Original file not stored for this run" if kw_file_name else "No file uploaded")

    rows: list[tuple[str, Any]] = [
        ("Website URL", s.get("website") or project.get("domain")),
        ("Audit date", run.get("created_at")),
        ("Run ID", f"Run {run_id}" + (f" (external: {run.get('external_run_id')})" if run.get("external_run_id") else "")),
        ("Started by", started_by or "Not recorded"),
        ("Niche", pick("website_niche")),
        ("Type", pick("website_type")),
        ("Target market", pick("target_market")),
        ("Target language", pick("target_language")),
        ("Description", pick("description")),
        ("Concept", pick("concept")),
        ("Competitor suggestions", ", ".join(s.get("competitor_suggestions") or []) or None),
        ("Keyword suggestions", ", ".join(s.get("keyword_suggestions") or []) or None),
        ("Keyword file", kw_file_name),
        ("Keyword file available", file_avail),
        ("Keyword rows", kw_count),
        ("Max pages", s.get("max_pages") or run.get("crawl_limit")),
        ("PageSpeed enabled", ("Yes" if s.get("pagespeed_enabled") else "No") if s else "Not recorded"),
    ]
    return run, project, rows, has_file


@app.get("/runs/{run_id}/settings", response_class=HTMLResponse)
def run_settings(run_id: int):
    run, project, rows, has_file = _load_run_settings(run_id)
    note = "" if run.get("settings_json") else "<p class='muted'>This audit predates settings snapshots — values shown are the website's saved settings.</p>"

    def _value_cell(label: str, value: Any) -> str:
        if label == "Keyword file" and value and has_file:
            return f"{safe(value)} <a class='btn small secondary' href='/runs/{run_id}/keyword-file/download' title='Download original file'>⬇ Download</a>"
        return safe(value if value not in (None, "") else "Not set")

    table = "".join(
        f"<tr><td style='width:240px'><strong>{escape(label)}</strong></td><td>{_value_cell(label, value)}</td></tr>"
        for label, value in rows
    )
    body = f"""
    <div class='page-head'>
      <h1>Audit Settings · Run {run_id}</h1>
      <a class='btn' href='/runs/{run_id}/settings.pdf'>Download Audit Setup PDF</a>
    </div>
    <p class='muted'><a href='/projects/{run['pid']}'>← {safe(site_name(run['domain']))}</a> · <a href='/runs/{run_id}'>Open report</a></p>
    {note}
    <div class='section'><table>{table}</table></div>
    """
    return html_page(f"Audit Settings · Run {run_id}", body)


@app.get("/runs/{run_id}/keyword-file/download")
def run_keyword_file_download(run_id: int):
    from fastapi.responses import Response

    with connect(DB_PATH) as conn:
        row = row_to_dict(conn.execute(
            "SELECT keyword_file_name, keyword_file_blob FROM runs WHERE id = ?", (run_id,)
        ).fetchone())
    if not row:
        raise HTTPException(status_code=404, detail="Run not found")
    blob = row.get("keyword_file_blob")
    if blob is None:
        raise HTTPException(status_code=404, detail="Original keyword file not stored for this run.")
    data = bytes(blob) if not isinstance(blob, (bytes, bytearray)) else bytes(blob)
    name = row.get("keyword_file_name") or f"keywords-run{run_id}.dat"
    lower = name.lower()
    media = ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if lower.endswith(".xlsx")
             else "text/csv" if lower.endswith((".csv", ".tsv", ".txt")) else "application/octet-stream")
    return Response(data, media_type=media, headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/runs/{run_id}/settings.pdf")
def run_settings_pdf(run_id: int):
    from fastapi.responses import Response

    run, project, rows, _ = _load_run_settings(run_id)
    name = site_name(run.get("domain"))
    pdf_bytes = simple_pdf(
        f"SEO Audit Setup · {name}",
        f"Run {run_id} · {run.get('created_at') or ''} · generated by SEO Dashboard",
        rows,
    )
    return Response(
        pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="audit-setup-{name}-run{run_id}.pdf"'},
    )


@app.get("/runs/{run_id}", response_class=HTMLResponse)
def run_overview(run_id: int):
    with connect(DB_PATH) as conn:
        run = row_to_dict(conn.execute("SELECT r.*, p.domain FROM runs r JOIN projects p ON p.id = r.project_id WHERE r.id = ?", (run_id,)).fetchone())
        if not run:
            raise HTTPException(status_code=404, detail="Run not found")
        summary = row_to_dict(conn.execute("SELECT * FROM run_summary WHERE run_id = ?", (run_id,)).fetchone()) or {}
        pages = rows_to_dicts(conn.execute("SELECT * FROM pages WHERE run_id = ? ORDER BY id", (run_id,)).fetchall())
        checks = rows_to_dicts(conn.execute("SELECT * FROM checks WHERE run_id = ?", (run_id,)).fetchall())
        task_counts = {
            row["page_id"]: row["c"]
            for row in conn.execute(
                "SELECT page_id, COUNT(*) AS c FROM tasks WHERE run_id = ? AND status = 'Open' GROUP BY page_id",
                (run_id,),
            ).fetchall()
        }

    website_rows = sorted(build_website_health_rows(run, pages, checks), key=lambda r: severity_rank(r.get("status")))
    website_status = phase_status([row["status"] for row in website_rows])
    page_health_status = phase_status([row["status"] for row in checks if str(row["check_type"]).startswith("page_")])
    keyword_status = phase_status([
        row["status"]
        for row in checks
        if row["check_type"]
        in {
            "current_optimized_keyword",
            "better_keyword_suggestion",
            "keyword_density",
            "internal_linking_anchors",
            "image_alt_title",
            "text_relevance_input",
        }
    ])
    readability_status = phase_status([row["status"] for row in checks if row["check_type"] in {"readability_score", "text_html_ratio", "rich_snippets", "mobile_friendliness"}])

    cards = f"""
    <div class="cards">
      <div id="website-health-card" class="card {status_class(website_status)}"><strong>Overall Website Health</strong><span class="kpi">{safe(website_status)}</span><div class="small">Pages: {safe(summary.get('total_pages', 0))}</div></div>
      <div class="card {status_class(page_health_status)}"><strong>Each Page Health</strong><span class="kpi">{safe(summary.get('total_pages', 0))}</span><div class="small">Crawled pages checked</div></div>
      <div id="keywords" class="card {status_class(keyword_status)}"><strong>Keyword Check</strong><span class="kpi">{safe(keyword_status)}</span><div class="small">Keyword and image targeting</div></div>
      <div id="readability" class="card {status_class(readability_status)}"><strong>Readability</strong><span class="kpi">{safe(readability_status)}</span><div class="small">Content, ratio, schema, mobile</div></div>
    </div>
    """

    website_table = "".join(
        f"<tr class='frow {status_class(row.get('status'))}' data-f='{filter_tag(row.get('status'))}'><td>{check_label(row.get('check_type'))}</td><td>{safe(row.get('status'))}</td><td>{safe(row.get('score_label'))}</td><td>{safe(row.get('detail'))}</td><td>{safe(row.get('recommendation'))}</td><td>{safe(row.get('previous_value'))}</td><td>{safe(row.get('change_direction'))}</td></tr>"
        for row in website_rows
    )

    def _page_tags(page: dict[str, Any]) -> str:
        broken = page_is_broken(page)
        redirect = page_is_redirect(page)
        indexable = bool(page.get("is_indexable"))
        status_tag = "critical" if broken else ("needswork" if (redirect or not indexable) else "healthy")
        tags = [status_tag, "indexable" if indexable else "notindexable"]
        if broken or redirect:
            tags.append("brokenredirect")
        return " ".join(tags)

    page_rows = "".join(
        f"<tr class='frow' data-f='{_page_tags(page)}'><td><a href='/pages/{page['id']}'>{safe(page['url'])}</a></td><td>{safe(page.get('page_type'))}</td><td>{safe(page.get('http_status'))}</td><td>{'Yes' if page.get('is_indexable') else 'No'}</td><td>{safe(page.get('word_count') or 0)}</td><td>{safe(task_counts.get(page['id'], 0))}</td></tr>"
        for page in pages
    )
    status_val = str(run.get("status") or "")
    if status_val.startswith("running"):
        banner = (
            "<meta http-equiv='refresh' content='15'>"
            "<p style='padding:12px;background:#fff3cd;border:1px solid #ffe08a;border-radius:6px'>"
            "&#9203; <strong>Crawl in progress…</strong> The whole site is being crawled in the background "
            "(usually 1&ndash;3 minutes). All pages appear at once when it finishes. This page refreshes automatically.</p>"
        )
    elif status_val.startswith("error"):
        banner = (
            "<p style='padding:12px;background:#f4cccc;border:1px solid #e6999a;border-radius:6px'>"
            f"&#9888; <strong>Crawl error.</strong> {safe(status_val)}</p>"
        )
    else:
        banner = ""

    # --- treeview navigation (counts + jump links) ---------------------------
    crit_pages = sum(1 for p in pages if page_is_broken(p))
    needs_pages = sum(1 for p in pages if not page_is_broken(p) and (page_is_redirect(p) or not p.get("is_indexable")))
    healthy_pages = len(pages) - crit_pages - needs_pages
    open_tasks_total = summary.get("open_tasks") or sum(task_counts.values())
    tree = f"""
    <details class='tree' open>
      <summary>Run navigation</summary>
      <ul>
        <li><a href='#website-health'>Website Health</a> <span class='cnt'>({safe(website_status)})</span></li>
        <li><a href='#pages' onclick="flt('pl','all')">Pages</a> <span class='cnt'>({len(pages)})</span>
          <ul>
            <li><a href='#pages' onclick="flt('pl','critical')">Critical pages</a> <span class='cnt'>({crit_pages})</span></li>
            <li><a href='#pages' onclick="flt('pl','needswork')">Needs Work pages</a> <span class='cnt'>({needs_pages})</span></li>
            <li><a href='#pages' onclick="flt('pl','healthy')">Healthy pages</a> <span class='cnt'>({healthy_pages})</span></li>
          </ul>
        </li>
        <li><a href='#keywords'>Keyword Check</a> <span class='cnt'>({safe(keyword_status)})</span></li>
        <li><a href='#readability'>Readability</a> <span class='cnt'>({safe(readability_status)})</span></li>
        <li><a href='/runs/{run_id}/tasks'>Tasks</a> <span class='cnt'>({open_tasks_total} open)</span>
          <ul>
            <li><a href='/runs/{run_id}/tasks#open'>Open</a></li>
            <li><a href='/runs/{run_id}/tasks#high'>High priority</a></li>
            <li><a href='/runs/{run_id}/tasks#medium'>Medium priority</a></li>
            <li><a href='/runs/{run_id}/tasks#low'>Low priority</a></li>
          </ul>
        </li>
      </ul>
    </details>
    """

    return html_page(
        f"Run {run_id}",
        f"""
        <div class='report-head'>
          <h1 class='report-title'>{safe(site_name(run['domain']))}</h1>
          <p class='muted'>SEO Audit &middot; Run {safe(run_id)} &middot; <a href='{safe(run['domain'])}' target='_blank' rel='noopener'>{safe(run['domain'])}</a>
          &middot; <a href='/runs/{run_id}/settings'>Audit settings</a> &middot; <a href='/runs/{run_id}/settings.pdf'>Setup PDF</a></p>
        </div>
        {banner}
        {cards}
        {tree}
        <p><a href='/runs/{run_id}/tasks'>Open recurring task board</a></p>
        <div id='website-health' class='section'>
          <div class='section-header'><h3>Overall Website Health</h3><span class='pill {status_class(website_status)}'>{safe(website_status)}</span></div>
          {filter_bar('wh', STATUS_FILTERS)}
          <table id='wh'><tr><th>Check</th><th>Status</th><th>Score / Value</th><th>What We Found</th><th>Recommendation</th><th>Previous</th><th>Change</th></tr>{website_table}</table>
        </div>
        <div id='pages' class='section'>
          <div class='section-header'><h3>Page List</h3><span class='pill'>Click a URL for details</span></div>
          {filter_bar('pl', [("all", "All"), ("critical", "Critical"), ("needswork", "Needs Work"), ("healthy", "Healthy"), ("indexable", "Indexable"), ("notindexable", "Not indexable"), ("brokenredirect", "Broken/Redirect")])}
          <table id='pl'><tr><th>URL</th><th>Page Type</th><th>HTTP</th><th>Indexable</th><th>Words</th><th>Open Tasks</th></tr>{page_rows}</table>
        </div>
        """,
    )


@app.get("/pages/{page_id}", response_class=HTMLResponse)
def page_detail(page_id: int):
    with connect(DB_PATH) as conn:
        page = row_to_dict(conn.execute("SELECT * FROM pages WHERE id = ?", (page_id,)).fetchone())
        if not page:
            raise HTTPException(status_code=404, detail="Page not found")
        checks = rows_to_dicts(conn.execute("SELECT * FROM checks WHERE page_id = ? ORDER BY id", (page_id,)).fetchall())
        tasks = rows_to_dicts(conn.execute("SELECT * FROM tasks WHERE page_id = ? ORDER BY id", (page_id,)).fetchall())
        try:
            link_evidence = rows_to_dicts(conn.execute(
                "SELECT * FROM internal_link_evidence WHERE page_id = ? ORDER BY direction, score DESC",
                (page_id,),
            ).fetchall())
        except Exception:
            link_evidence = []  # older databases (table created on next startup)
    checks_by_section: dict[str, list[dict[str, Any]]] = {
        "Each Page Health": [],
        "Keyword Check": [],
        "Readability": [],
    }
    for check in checks:
        section = SECTION_MAP.get(check["check_type"], "Readability")
        checks_by_section.setdefault(section, []).append(check)
    if not checks_by_section["Each Page Health"]:
        checks_by_section["Each Page Health"].append(
            {
                "check_type": "page_crawlability_indexability",
                "status": "Healthy" if page.get("is_indexable") else "Needs Work",
                "score_label": "Indexable" if page.get("is_indexable") else "Not Indexable",
                "detail": f"HTTP {page.get('http_status') or 'Not Available'}; indexable: {'Yes' if page.get('is_indexable') else 'No'}.",
                "recommendation": "No page-health blocker found." if page.get("is_indexable") else "Review noindex/canonical settings for this page.",
                "previous_value": "Not Available",
                "change_direction": "First run",
            }
        )

    def render_section(name: str, section_checks: list[dict[str, Any]]) -> str:
        # Keyword Check keeps its logical 1->6 order (later checks depend on the
        # earlier keyword decision). Every other section shows problems first.
        ordered = section_checks if name == "Keyword Check" else sorted(section_checks, key=lambda c: severity_rank(c.get("status")))
        section_status = phase_status([str(row.get("status")) for row in ordered if row.get("status")])
        table_id = "sec-" + name.lower().replace(" ", "").replace("/", "")

        def _found_cell(check: dict[str, Any]) -> str:
            detail = safe(check.get("detail"))
            if check.get("check_type") == "internal_linking_anchors":
                detail += " <a href='#internal-links' class='evlink'>View link evidence ↓</a>"
            return detail

        rows = "".join(
            f"<tr class='frow {status_class(check.get('status'))}' data-f='{filter_tag(check.get('status'))}'><td>{check_label(check.get('check_type'))}</td><td>{safe(check.get('status'))}</td><td>{safe(check.get('score_label'))}</td><td>{_found_cell(check)}</td><td>{safe(check.get('recommendation'))}</td><td>{safe(check.get('previous_value'))}</td><td>{safe(check.get('change_direction'))}</td></tr>"
            for check in ordered
        )
        return f"""
        <div class='section'>
          <div class='section-header'><h3>{safe(name)}</h3><span class='pill {status_class(section_status)}'>{safe(section_status)}</span></div>
          {filter_bar(table_id, STATUS_FILTERS)}
          <table id='{table_id}'><tr><th>Check</th><th>Status</th><th>Score / Value</th><th>What We Found</th><th>Recommendation</th><th>Previous</th><th>Change</th></tr>{rows}</table>
        </div>
        """

    sections = "".join(render_section(name, section_checks) for name, section_checks in checks_by_section.items())

    # --- Internal Link Evidence (content links only; boilerplate excluded) -----
    def _page_link(url: Any, linked_page_id: Any, current: bool = False) -> str:
        u = str(url or "")
        label = escape((urlparse(u).path or "/")[:60] or "/") if u else "—"
        if current:
            return f"<strong>{label}</strong> <span class='muted small'>(this page)</span>"
        inner = f"<a href='/pages/{int(linked_page_id)}'>{label}</a>" if linked_page_id else label
        ext = f" <a href='{escape(u)}' target='_blank' rel='noopener' title='Open live URL'>↗</a>" if u else ""
        return inner + ext

    # Visible table shows INCOMING content links only — pages that link TO this page.
    # Outgoing rows stay in internal_link_evidence (useful internally) but are hidden
    # here; a future optional toggle can surface them.
    incoming = [ev for ev in link_evidence if str(ev.get("direction")) == "Incoming"]

    def _ev_found(ev: dict[str, Any]) -> str:
        src = escape((urlparse(str(ev.get("source_url") or "")).path or "/")[:60] or "/")
        anchor = str(ev.get("anchor_text") or "").strip()
        anchor_txt = f"“{escape(anchor)}”" if anchor else "an empty anchor"
        mt = str(ev.get("match_type") or "").strip()
        match_txt = f" Anchor ↔ keyword match: {escape(mt)}." if mt else ""
        return f"This page is linked from {src} using {anchor_txt}.{match_txt}"

    ev_rows = ""
    for ev in incoming:
        ev_rows += (
            f"<tr class='frow' data-f='{filter_tag(ev.get('status'))} incoming'>"
            f"<td>{safe(ev.get('direction'))}</td>"
            f"<td>{_page_link(ev.get('source_url'), ev.get('source_page_id'), current=False)}</td>"
            f"<td>{_page_link(ev.get('target_url'), ev.get('target_page_id'), current=True)}</td>"
            f"<td>{safe(ev.get('anchor_text') or '(empty)')}</td>"
            f"<td class='small muted'>{safe((ev.get('anchor_context') or '')[:160])}</td>"
            f"<td>{safe(ev.get('match_type'))}</td>"
            f"<td>{safe(ev.get('score'))}</td>"
            f"<td><span class='pill {status_class(ev.get('status'))}'>{safe(ev.get('status'))}</span></td>"
            f"<td>{_ev_found(ev)}</td>"
            f"<td>{safe(ev.get('recommendation'))}</td></tr>"
        )
    ev_kw = next((str(ev.get("keyword")) for ev in incoming if ev.get("keyword")), "")
    if incoming:
        ev_note = f"Checked against the current keyword “{escape(ev_kw)}”. " if ev_kw else ""
        evidence_section = f"""
        <div id='internal-links' class='section'>
          <div class='section-header'><h3>Internal Link Evidence</h3>
            <span class='pill'>{len(incoming)} incoming · content links only</span></div>
          <p class='muted small'>{ev_note}Showing incoming links only — pages that link <em>to</em> this page. Header, footer, navigation, menu and cookie-banner links are excluded. Click a source to open its page report; ↗ opens the live URL.</p>
          {filter_bar('linkev', [("all", "All"), ("healthy", "Healthy"), ("needswork", "Needs Work")])}
          <table id='linkev'><tr><th>Direction</th><th>Source Page</th><th>Target Page</th><th>Anchor Text</th><th>Context</th><th>Match Type</th><th>Score</th><th>Status</th><th>What We Found</th><th>Recommendation</th></tr>{ev_rows}</table>
        </div>
        """
    else:
        evidence_section = """
        <div id='internal-links' class='section'>
          <div class='section-header'><h3>Internal Link Evidence</h3></div>
          <p class='muted'>No content-body internal links point to this page after excluding header/footer/navigation.</p>
        </div>
        """

    tasks = sorted(tasks, key=lambda t: priority_rank(t.get("priority")))
    task_rows = "".join(
        f"<tr class='frow' data-f='{priority_rank_tag(task.get('priority'))} {'done' if str(task.get('done')).strip().lower() in ('yes','done','true') else 'open'}'><td>{safe(task['priority'])}</td><td>{check_label(task['check_type'])}</td><td>{safe(task['what_found'])}</td><td>{safe(task['recommendation'])}</td><td>{safe(task['done'])}</td></tr>"
        for task in tasks
    )
    return html_page(
        "Page Detail",
        f"""
        <h1>Page Detail</h1>
        <p><a href='/runs/{page['run_id']}'>Back to run</a></p>
        <h2>{safe(page['url'])}</h2>
        <div class='cards'>
          <div class='card'><strong>Page Type</strong><span class='kpi'>{safe(page.get('page_type'))}</span></div>
          <div class='card'><strong>HTTP</strong><span class='kpi'>{safe(page.get('http_status'))}</span></div>
          <div class='card'><strong>Indexable</strong><span class='kpi'>{'Yes' if page.get('is_indexable') else 'No'}</span></div>
          <div class='card'><strong>Words</strong><span class='kpi'>{safe(page.get('word_count') or 0)}</span></div>
        </div>
        {sections}
        {evidence_section}
        <div class='section'>
          <div class='section-header'><h3>Task List</h3><span class='pill'>Problems first &middot; human fixes, then recheck</span></div>
          {filter_bar('ptasks', TASK_FILTERS)}
          <table id='ptasks'><tr><th>Priority</th><th>Check</th><th>What Found</th><th>Recommendation</th><th>Done</th></tr>{task_rows}</table>
        </div>
        """,
    )


@app.get("/runs/{run_id}/tasks", response_class=HTMLResponse)
def task_board(run_id: int):
    with connect(DB_PATH) as conn:
        tasks = rows_to_dicts(
            conn.execute(
                """
                SELECT t.*, p.url
                FROM tasks t
                LEFT JOIN pages p ON p.id = t.page_id
                WHERE t.run_id = ?
                ORDER BY CASE t.priority WHEN 'High' THEN 1 WHEN 'Medium' THEN 2 ELSE 3 END, t.id
                """,
                (run_id,),
            ).fetchall()
        )
    rows = "".join(
        f"<tr class='frow' data-f='{priority_rank_tag(task.get('priority'))} {'done' if str(task.get('done')).strip().lower() in ('yes','done','true') else 'open'}'><td>{safe(task['priority'])}</td><td><a href='/pages/{task['page_id']}'>{safe(task.get('url'))}</a></td><td>{check_label(task['check_type'])}</td><td>{safe(task['what_found'])}</td><td>{safe(task['recommendation'])}</td><td>{safe(task['status'])}</td><td>{safe(task['done'])}</td></tr>"
        for task in tasks
    )
    return html_page(
        "Task Board",
        f"""
        <h1>Recurring Task Board</h1>
        <p><a href='/runs/{run_id}'>Back to run</a></p>
        <div class='section'>
          {filter_bar('tasks', TASK_FILTERS)}
          <table id='tasks'><tr><th>Priority</th><th>Page</th><th>Check</th><th>What Found</th><th>Recommendation</th><th>Status</th><th>Done</th></tr>{rows}</table>
        </div>
        """,
    )


# --- Off-Page / Recurring SEO module ------------------------------------------
# Mounted last, after all shared helpers above are defined, so recurring.py can
# import them lazily at request time without any circular-import issue.
from .recurring import router as recurring_router, project_recurring_block  # noqa: E402
from .connections import router as connections_router, project_connections_block  # noqa: E402

app.include_router(recurring_router)
app.include_router(connections_router)
