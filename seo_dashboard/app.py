import json
import os
import time
from html import escape
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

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
    select_keyword,
    status_from_ratio,
    text_html_ratio,
)
from .crawler import crawl_site
from .db import DEFAULT_DB_PATH, connect, init_db, row_to_dict, rows_to_dicts


DB_PATH = Path(os.environ.get("SEO_DASHBOARD_DB", str(DEFAULT_DB_PATH)))
app = FastAPI(title="SEO Dashboard", version="0.1.0")


# --- Optional password protection for the viewer pages -----------------------
# Set DASHBOARD_PASSWORD (and optionally DASHBOARD_USER) to require Basic Auth on
# the HTML pages. Left unset locally => no auth (unchanged behaviour). The API
# endpoints n8n calls (/crawl, /ingest, /healthz) stay open so automation works.
import base64
import secrets

DASHBOARD_USER = os.environ.get("DASHBOARD_USER", "director")
DASHBOARD_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
# Public base URL used for share/redirect links (e.g. https://your-dashboard-host.example.com).
# When unset, links fall back to the host the request came in on. Set this on the
# server so links stay correct even if the app is reached via an internal address.
DASHBOARD_BASE_URL = os.environ.get("DASHBOARD_BASE_URL", "").rstrip("/")
_AUTH_EXEMPT = {"/healthz", "/crawl", "/ingest", "/docs", "/openapi.json", "/redoc"}


@app.middleware("http")
async def _basic_auth(request: Request, call_next):
    if DASHBOARD_PASSWORD and request.url.path not in _AUTH_EXEMPT:
        header = request.headers.get("authorization", "")
        ok = False
        if header.startswith("Basic "):
            try:
                user, _, pw = base64.b64decode(header[6:]).decode("utf-8").partition(":")
                ok = secrets.compare_digest(user, DASHBOARD_USER) and secrets.compare_digest(pw, DASHBOARD_PASSWORD)
            except Exception:
                ok = False
        if not ok:
            from fastapi.responses import Response

            return Response(
                "Authentication required.",
                status_code=401,
                headers={"WWW-Authenticate": 'Basic realm="SEO Dashboard"'},
            )
    return await call_next(request)


def public_base_url(request: Request) -> str:
    """Base URL for share/redirect links. Prefers DASHBOARD_BASE_URL (the public
    domain, e.g. https://your-dashboard-host.example.com); otherwise uses the request's own host."""
    return DASHBOARD_BASE_URL or str(request.base_url).rstrip("/")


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


class IngestPayload(BaseModel):
    project: ProjectIn
    run: RunIn
    site_health: SiteHealthIn | None = None
    pages: list[PageIn] = Field(default_factory=list)
    keyword_data: list[KeywordRowIn] = Field(default_factory=list)


@app.on_event("startup")
def startup() -> None:
    init_db(DB_PATH)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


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
        for page in payload.pages:
            page_dict = page.model_dump()
            page_id = insert_page(conn, run_id, page_dict)
            visible_text = clean_text(page.visible_text) or clean_text(page.raw_html)
            raw_html = page.raw_html or ""
            insert_snapshot(conn, page_id, visible_text, raw_html)
            insert_links(conn, page_id, page.internal_links)
            insert_images(conn, page_id, page.images)
            task_count += compute_and_insert_checks(conn, run_id, page_id, page_dict, visible_text, raw_html, keyword_rows, project_context)
            page_count += 1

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


@app.post("/crawl")
async def crawl(req: CrawlRequest, request: Request, background_tasks: BackgroundTasks) -> dict[str, Any]:
    """Crawl an entire site, in the background, and produce a full run.

    Returns immediately with a run id so the caller (n8n) never times out. The crawl
    runs in the background and the dashboard fills in as it finishes. n8n only needs to
    POST {project, keyword_data, max_pages, pagespeed_api_key}.
    """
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

    with connect(DB_PATH) as conn:
        project_id = upsert_project(conn, req.project)
        previous_run_id = get_previous_run_id(conn, project_id)
        run_id = create_run(conn, project_id, previous_run_id, run, None)
        insert_keyword_data(conn, run_id, req.keyword_data)
        conn.commit()

    background_tasks.add_task(_run_crawl_job, run_id, req)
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

        with connect(DB_PATH) as conn:
            for p in pages_raw:
                page = PageIn(**{k: v for k, v in p.items() if k in page_fields})
                page_dict = page.model_dump()
                page_id = insert_page(conn, run_id, page_dict)
                visible_text = clean_text(page.visible_text) or clean_text(page.raw_html)
                raw_html = page.raw_html or ""
                insert_snapshot(conn, page_id, visible_text, raw_html)
                insert_links(conn, page_id, page.internal_links)
                insert_images(conn, page_id, page.images)
                compute_and_insert_checks(
                    conn, run_id, page_id, page_dict, visible_text, raw_html, keyword_rows, project_context
                )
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


def upsert_project(conn, project: ProjectIn) -> int:
    row = conn.execute("SELECT id FROM projects WHERE domain = ?", (project.domain,)).fetchone()
    if row:
        return int(row["id"])
    cur = conn.execute("INSERT INTO projects (name, domain) VALUES (?, ?)", (project.name, project.domain))
    return int(cur.lastrowid)


def get_previous_run_id(conn, project_id: int) -> int | None:
    row = conn.execute(
        "SELECT id FROM runs WHERE project_id = ? ORDER BY id DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    return int(row["id"]) if row else None


def create_run(conn, project_id: int, previous_run_id: int | None, run: RunIn, site_health: SiteHealthIn | None = None) -> int:
    cur = conn.execute(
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
    return int(cur.lastrowid)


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
    cur = conn.execute(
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
    return int(cur.lastrowid)


def insert_snapshot(conn, page_id: int, visible_text: str, raw_html: str) -> None:
    conn.execute(
        "INSERT INTO page_snapshots (page_id, content_hash, visible_text, raw_html) VALUES (?, ?, ?, ?)",
        (page_id, content_hash(raw_html, visible_text), visible_text, raw_html),
    )


def insert_links(conn, page_id: int, links: list[LinkIn]) -> None:
    for link in links:
        conn.execute(
            "INSERT INTO internal_links (page_id, target_url, anchor_text, is_internal) VALUES (?, ?, ?, ?)",
            (page_id, link.target_url, link.anchor_text, 1 if link.is_internal else 0),
        )


def insert_images(conn, page_id: int, images: list[ImageIn]) -> None:
    for image in images:
        conn.execute(
            "INSERT INTO images (page_id, src, alt, title) VALUES (?, ?, ?, ?)",
            (page_id, image.src, image.alt, image.title),
        )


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


def internal_anchor_check(page: dict[str, Any], keyword: str) -> tuple[str, str, str]:
    links = page.get("internal_links") or []
    if not links:
        return "Needs Work", "0 internal links or anchors were provided for this page.", "Add internal links using descriptive anchors related to the recommended keyword."
    anchors = [str(link.get("anchor_text") or "").strip() for link in links if str(link.get("anchor_text") or "").strip()]
    if not anchors:
        return "Needs Work", f"{len(links)} internal links were provided, but anchor text was empty.", "Add descriptive anchor text for internal links."
    if keyword and keyword != "Keyword Gap":
        keyword_tokens = set(meaningful_words(keyword))
        anchor_tokens = set(meaningful_words(" ".join(anchors)))
        if keyword_tokens and keyword_tokens & anchor_tokens:
            return "Healthy", f"{len(links)} internal link(s) were checked. Anchor text is related to {keyword}.", "Keep internal anchors descriptive and natural."
        return "Needs Work", f"{len(links)} internal link(s) were checked, but anchors do not clearly support {keyword}.", "Add internal links from related pages using anchor text close to the target keyword."
    return "Keyword Gap", f"{len(links)} internal link(s) were checked, but no confirmed target keyword was assigned.", "Assign a keyword first, then align internal anchor text."


def text_relevance_check(visible_text: str, page: dict[str, Any], project_context: dict[str, Any]) -> tuple[str, str, str]:
    word_total = len(meaningful_words(visible_text))
    if word_total == 0:
        return "Skipped / Not Available", "No visible page text was provided for relevance checking.", "Send full visible_text from n8n so the dashboard can check relevance."
    context_parts: list[str] = []
    for key in ["website_niche", "target_market", "target_language", "description", "concept", "website_type"]:
        value = project_context.get(key)
        if value:
            context_parts.append(str(value))
    for key in ["keyword_suggestions", "competitor_suggestions"]:
        values = project_context.get(key) or []
        if isinstance(values, list):
            context_parts.extend(str(value) for value in values)
    context_terms = set(meaningful_words(" ".join(context_parts)))
    page_terms = set(meaningful_words(visible_text + " " + str(page.get("title") or "") + " " + str(page.get("h1") or "")))
    matches = sorted(context_terms & page_terms)
    if len(matches) >= 2:
        return "Healthy", f"Page text matches the provided input through: {', '.join(matches[:8])}.", "Keep content aligned with the website niche, market, language, description, concept, and page intent."
    return "Needs Work", "Page text needs review against the provided website niche, target market, language, description, concept, and type.", "Add page copy that clearly matches the initial business input and page intent."


def compute_and_insert_checks(conn, run_id: int, page_id: int, page: dict[str, Any], visible_text: str, raw_html: str, keyword_rows: list[dict[str, Any]], project_context: dict[str, Any]) -> int:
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

    schema_check_status, schema_detail = schema_status(raw_html)
    checks.append(("rich_snippets", None, schema_check_status, schema_detail, "Add relevant structured data such as Product, BreadcrumbList, Article, or Organization where appropriate."))

    mobile_check_status, mobile_detail = mobile_status(raw_html)
    checks.append(("mobile_friendliness", None, mobile_check_status, mobile_detail, "Add viewport and responsive image support where missing."))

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

    # 1) Current focus keyword (evidence-based)
    if current_keyword and current_keyword != "Not Available":
        cur_status = "Healthy"
        cur_detail = f"Detected focus keyword “{current_keyword}” from {keyword_pick['current_evidence']}."
    else:
        cur_status = "Needs Work"
        cur_detail = "No clear focus keyword could be detected from the URL, title, H1, or body text."
    checks.append((
        "current_optimized_keyword", None, cur_status, cur_detail,
        "Use one clear target keyword across the title, H1, meta description, body copy, anchors, and image text.",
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

    # 3) Keyword density on the FINAL target keyword (better if recommended, else current)
    density = keyword_density(visible_text, final_keyword)
    low_text_warning = ""
    if density["word_count"] and density["word_count"] < 50:
        low_text_warning = " Only a small amount of page text was available, so this is approximate."
    if density["occurrences"] is None or not density["word_count"]:
        density_status = "Skipped / Not Available"
        density_detail = "Keyword density was skipped (no target keyword, or no readable text on this page)."
    else:
        if density.get("match_type") == "token_coverage":
            density_detail = (
                f"The exact phrase “{final_keyword}” was not found, but its terms appear "
                f"{density['occurrences']} time(s) in {density['word_count']} meaningful words.{low_text_warning}"
            )
        else:
            density_detail = f"“{final_keyword}” appears {density['occurrences']} time(s) in {density['word_count']} meaningful words.{low_text_warning}"
        density_status = "Healthy" if (density["density"] is not None and 0.5 <= density["density"] <= 2.5) else "Needs Work"
    checks.append(("keyword_density", density["density"], density_status, density_detail, f"Use “{final_keyword}” naturally in headings, opening copy, body text, anchors, and image text."))

    # 4) Internal linking / anchors vs the final keyword
    anchor_status, anchor_detail, anchor_rec = internal_anchor_check(page, final_keyword)
    checks.append(("internal_linking_anchors", None, anchor_status, anchor_detail, anchor_rec))

    # 5) Image alt / title vs the final keyword
    image_status, image_detail, _, _ = image_alt_status(page.get("images") or [])
    image_kw_note = ""
    if final_keyword and final_keyword != "Not Available":
        imgs = page.get("images") or []
        kw_tokens = set(meaningful_words(final_keyword))
        relevant = sum(1 for im in imgs if kw_tokens & set(meaningful_words(str(im.get("alt") or "") + " " + str(im.get("title") or ""))))
        image_kw_note = f" {relevant} image(s) mention the target keyword in alt/title text."
    checks.append((
        "image_alt_title", None, image_status, image_detail + image_kw_note,
        f"Add descriptive image alt text; include “{final_keyword}” only where it accurately describes the image.",
    ))

    # 6) Text relevance to the initial business input
    relevance_status, relevance_detail, relevance_rec = text_relevance_check(visible_text, page, project_context)
    checks.append(("text_relevance_input", None, relevance_status, relevance_detail, relevance_rec))

    for check_type, score, status, detail, recommendation in checks:
        previous_value, change = previous_check(conn, run_id, page.get("url"), check_type, score)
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
    return created_tasks


def previous_check(conn, run_id: int, url: str | None, check_type: str, score: float | None) -> tuple[str, str]:
    row = conn.execute("SELECT previous_run_id FROM runs WHERE id = ?", (run_id,)).fetchone()
    previous_run_id = row["previous_run_id"] if row else None
    if not previous_run_id or not url:
        return "Not Available", "First run"
    prev = conn.execute(
        """
        SELECT c.score_numeric, c.status
        FROM checks c
        JOIN pages p ON p.id = c.page_id
        WHERE p.run_id = ? AND p.url = ? AND c.check_type = ?
        LIMIT 1
        """,
        (previous_run_id, url, check_type),
    ).fetchone()
    if not prev:
        return "Not Available", "First page run"
    previous_score = prev["score_numeric"]
    if score is None or previous_score is None:
        return str(previous_score if previous_score is not None else prev["status"]), "Not Available"
    delta = round(score - previous_score, 2)
    if delta > 0:
        return str(previous_score), f"Improved by {delta}"
    if delta < 0:
        return str(previous_score), f"Declined by {abs(delta)}"
    return str(previous_score), "No change"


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
        INSERT OR REPLACE INTO run_summary (
            run_id, total_pages, healthy_count, needs_work_count, critical_count,
            open_tasks, avg_readability_score, avg_text_html_ratio,
            mobile_critical_pages, rich_snippet_missing_pages
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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

    code_404 = site.get("proper_404_status_code")
    if code_404 == 404:
        status_404 = "Healthy"
        detail_404 = "Test URL returned HTTP 404."
        rec_404 = "The site appears to return a proper 404 for missing URLs."
    elif code_404 is None:
        status_404 = "Skipped / Not Available"
        detail_404 = "404 test evidence was not provided by n8n."
        rec_404 = "Send fake-URL 404 test status from n8n."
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
            body {{ font-family: Arial, sans-serif; margin: 0; color: #111; background: #f4f6f8; }}
            header {{ background: #111; color: white; padding: 16px 28px; }}
            main {{ padding: 24px 28px 48px; }}
            h1 {{ margin: 0 0 8px; }}
            h2 {{ margin-top: 28px; }}
            h3 {{ margin: 0 0 10px; }}
            table {{ border-collapse: collapse; width: 100%; background: white; }}
            th, td {{ border: 1px solid #ddd; padding: 9px; vertical-align: top; }}
            th {{ background: #111; color: white; }}
            a {{ color: #0b57d0; }}
            .cards {{ display: grid; grid-template-columns: repeat(4, minmax(180px, 1fr)); gap: 12px; margin: 20px 0; }}
            .card {{ background: white; border: 1px solid #ddd; padding: 16px; min-height: 92px; }}
            .card strong {{ display: block; font-size: 16px; margin-bottom: 8px; }}
            .kpi {{ font-size: 24px; font-weight: 700; }}
            .section {{ background: white; border: 1px solid #ddd; padding: 18px; margin: 18px 0; }}
            .section-header {{ display: flex; justify-content: space-between; gap: 16px; align-items: baseline; margin-bottom: 12px; }}
            .pill {{ display: inline-block; padding: 4px 9px; border: 1px solid #ccc; background: #f6f7f8; }}
            .Healthy {{ background: #d9ead3; }}
            .NeedsWork, .Needs\\ Work {{ background: #fff2cc; }}
            .Critical {{ background: #f4cccc; }}
            .KeywordGap, .NotIndexable, .Redirect, .Broken {{ background: #fff2cc; }}
            .NotAvailable, .SkippedNotAvailable {{ background: #eeeeee; }}
            .muted {{ color: #666; }}
            .small {{ font-size: 13px; }}
            .fbar {{ margin: 8px 0; }}
            .fbar button {{ padding: 4px 10px; margin: 0 5px 5px 0; border: 1px solid #ccc; background: #fff; cursor: pointer; border-radius: 4px; font-size: 12px; }}
            .fbar button.active {{ background: #222; color: #fff; border-color: #222; }}
            th[data-col] {{ cursor: pointer; user-select: none; }}
            th[data-col]:hover {{ background: #333; }}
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
          </style>
        </head>
        <body><header><strong>SEO Dashboard</strong></header><main>{body}</main>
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


@app.get("/", response_class=HTMLResponse)
def runs_list():
    init_db(DB_PATH)
    with connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT r.id, r.external_run_id, r.created_at, p.domain, s.total_pages, s.open_tasks,
                   s.healthy_count, s.needs_work_count, s.critical_count, s.avg_readability_score
            FROM runs r
            JOIN projects p ON p.id = r.project_id
            LEFT JOIN run_summary s ON s.run_id = r.id
            ORDER BY r.id DESC
            """
        ).fetchall()
    table_rows = "".join(
        f"<tr><td><a href='/runs/{row['id']}'>Run {row['id']}</a></td><td>{row['domain']}</td><td>{row['created_at']}</td><td>{row['total_pages'] or 0}</td><td>{row['open_tasks'] or 0}</td><td>{row['avg_readability_score'] or 'Not Available'}</td></tr>"
        for row in rows
    )
    return html_page("Runs", f"<h1>Runs</h1><table><tr><th>Run</th><th>Domain</th><th>Date</th><th>Pages</th><th>Open Tasks</th><th>Avg Readability</th></tr>{table_rows}</table>")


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
        <h1>Workflow 1 Report</h1>
        <p class='muted'>Run {safe(run_id)} · {safe(run['domain'])}</p>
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
        rows = "".join(
            f"<tr class='frow {status_class(check.get('status'))}' data-f='{filter_tag(check.get('status'))}'><td>{check_label(check.get('check_type'))}</td><td>{safe(check.get('status'))}</td><td>{safe(check.get('score_label'))}</td><td>{safe(check.get('detail'))}</td><td>{safe(check.get('recommendation'))}</td><td>{safe(check.get('previous_value'))}</td><td>{safe(check.get('change_direction'))}</td></tr>"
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
