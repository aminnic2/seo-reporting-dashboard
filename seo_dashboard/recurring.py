"""Off-Page / Recurring SEO module (Phase 1).

A separate FastAPI router, mounted by app.py, that does NOT touch the existing On-Page
audit flow. It:

  * shows a recurring-check form per project (prefilled from the project + latest run),
  * runs a *manual* recurring check synchronously (pure DB work — no crawl),
  * loads the previous on-page report/tasks for the selected baseline run,
  * rechecks every open baseline issue by comparing it to the project's newest on-page
    run (Fixed / Improved / Still Open / Declined / Not Rechecked) — decision A1,
  * builds a Recurring Task List and a Final Recurring SEO Report,
  * renders Search Console / GA4 / Trends / Blog sections as graceful "not configured"
    states (real connectors land in later phases, behind the same interface).

Shared presentation helpers (html_page, safe, pills, filter bars) are imported from
``app`` lazily at request time, which keeps this module fully decoupled and avoids any
import cycle. Low-level DB helpers come straight from ``db``.
"""
from __future__ import annotations

import csv
import datetime as _dt
import io
import json
import os
import re
import time
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .db import DEFAULT_DB_PATH, connect, insert_returning_id, row_to_dict, rows_to_dicts
from .integrations import ga4_service, search_console_service, trends_service

DB_PATH = Path(os.environ.get("SEO_DASHBOARD_DB", str(DEFAULT_DB_PATH)))
router = APIRouter(tags=["recurring"])

# --------------------------------------------------------------------------- #
# Date range (Phase 6.1) — presets + custom, validated; stored in settings_json
# --------------------------------------------------------------------------- #
GSC_MAX_LOOKBACK_DAYS = 480  # ~16 months (Search Console limit)


def _fallback_range(notice: str) -> dict[str, Any]:
    today = _dt.date.today()
    s, e = today - _dt.timedelta(days=28), today
    return {"preset": "last_28", "start": s.isoformat(), "end": e.isoformat(),
            "label": f"Last 28 days ({s.isoformat()} → {e.isoformat()})", "notice": notice}


def _resolve_date_range(preset: str, start_s: str, end_s: str) -> dict[str, Any]:
    """Resolve a preset/custom selection into concrete ISO start/end + a display label.
    Bad/invalid custom input falls back to Last 28 days with a notice (never raises)."""
    today = _dt.date.today()
    iso = lambda d: d.isoformat()  # noqa: E731
    preset = (preset or "last_28").strip()
    if preset == "custom":
        try:
            s = _dt.date.fromisoformat((start_s or "").strip())
            e = _dt.date.fromisoformat((end_s or "").strip())
        except Exception:
            return _fallback_range("Invalid custom dates — defaulted to Last 28 days.")
        if e > today:
            e = today
        earliest = today - _dt.timedelta(days=GSC_MAX_LOOKBACK_DAYS)
        if s < earliest:
            s = earliest
        if s > e:
            return _fallback_range("Custom start date is after the end date — defaulted to Last 28 days.")
        return {"preset": "custom", "start": iso(s), "end": iso(e), "label": f"Custom ({iso(s)} → {iso(e)})", "notice": None}
    presets = {
        "yesterday": (today - _dt.timedelta(days=1), today - _dt.timedelta(days=1), "Yesterday"),
        "last_7": (today - _dt.timedelta(days=7), today, "Last 7 days"),
        "last_28": (today - _dt.timedelta(days=28), today, "Last 28 days"),
        "last_90": (today - _dt.timedelta(days=90), today, "Last 90 days"),
    }
    s, e, name = presets.get(preset, presets["last_28"])
    used = preset if preset in presets else "last_28"
    return {"preset": used, "start": iso(s), "end": iso(e), "label": f"{name} ({iso(s)} → {iso(e)})", "notice": None}


def _date_range_of(rr: dict[str, Any]) -> dict[str, Any]:
    """Stored date range for a recurring run (for display). Old runs default to Last 28 days."""
    try:
        sj = json.loads(rr.get("settings_json") or "{}")
    except Exception:
        sj = {}
    start, end = sj.get("date_start"), sj.get("date_end")
    return {
        "label": sj.get("date_label") or "Last 28 days",
        "inline": (f"{start} → {end}" if start and end else "the last 28 days"),
        "notice": sj.get("date_notice"),
        "start": start, "end": end,
    }


# --------------------------------------------------------------------------- #
# Shared helpers from app.py (lazy import → no circular import at module load)
# --------------------------------------------------------------------------- #
def _ui():
    from . import app

    return app


# --------------------------------------------------------------------------- #
# Pure helpers (no UI / no app import)
# --------------------------------------------------------------------------- #
# Higher = healthier. Unknown / Not Available = 0 so it never looks "better" than
# a real status during comparison.
_HEALTH_SCORE = {
    "Healthy": 3,
    "Needs Work": 2, "Keyword Gap": 2, "Not Indexable": 2, "Redirect": 2,
    "Critical": 1, "Broken": 1,
}


def _hscore(status: Any) -> int:
    return _HEALTH_SCORE.get(str(status or "").strip(), 0)


def _norm_url(u: Any) -> str:
    s = str(u or "").strip()
    if not s:
        return ""
    p = urlparse(s if "//" in s else "//" + s)
    path = (p.path or "/").rstrip("/") or "/"
    return f"{p.netloc.lower()}{path}"


def _is_open(done: Any) -> bool:
    return str(done or "").strip().lower() not in ("yes", "done", "true")


def _result_pill(result: str) -> str:
    return {
        "Fixed": "Healthy",
        "Improved": "NeedsWork",
        "Still Open": "NeedsWork",
        "Declined": "Critical",
        "Not Rechecked": "NotAvailable",
    }.get(result, "NotAvailable")


def _result_tag(result: str) -> str:
    return result.lower().replace(" ", "")


def _split_list(value: str) -> list[str]:
    return [part.strip() for part in str(value or "").replace("\n", ",").split(",") if part.strip()]


# --------------------------------------------------------------------------- #
# Data loading + recheck computation (decision A1)
# --------------------------------------------------------------------------- #
def _latest_run_id(conn, project_id: int) -> int | None:
    row = conn.execute(
        "SELECT id FROM runs WHERE project_id = ? ORDER BY id DESC LIMIT 1", (project_id,)
    ).fetchone()
    return int(row_to_dict(row)["id"]) if row else None


def _project_runs(conn, project_id: int) -> list[dict[str, Any]]:
    return rows_to_dicts(conn.execute(
        """
        SELECT r.id, r.created_at, r.status,
               s.total_pages, s.open_tasks, s.healthy_count, s.needs_work_count, s.critical_count
        FROM runs r LEFT JOIN run_summary s ON s.run_id = r.id
        WHERE r.project_id = ? ORDER BY r.id DESC
        """,
        (project_id,),
    ).fetchall())


def _latest_run_settings(conn, project_id: int) -> dict[str, Any]:
    row = row_to_dict(conn.execute(
        "SELECT settings_json FROM runs WHERE project_id = ? ORDER BY id DESC LIMIT 1", (project_id,)
    ).fetchone())
    if not row:
        return {}
    try:
        return json.loads(row.get("settings_json") or "{}")
    except Exception:
        return {}


def _baseline_tasks(conn, baseline_run_id: int) -> list[dict[str, Any]]:
    """Open issues recorded at the baseline run (tasks are only created for problems)."""
    tasks = rows_to_dicts(conn.execute(
        """
        SELECT t.id, t.page_id, t.check_type, t.priority, t.issue, t.what_found,
               t.recommendation, t.done, p.url
        FROM tasks t LEFT JOIN pages p ON p.id = t.page_id
        WHERE t.run_id = ? ORDER BY t.id
        """,
        (baseline_run_id,),
    ).fetchall())
    return [t for t in tasks if _is_open(t.get("done"))]


def _compare_index(conn, compare_run_id: int) -> dict[tuple[str, str], dict[str, Any]]:
    """(normalized url, check_type) -> latest-run check, for fast recheck lookups."""
    rows = rows_to_dicts(conn.execute(
        """
        SELECT c.check_type, c.status, c.score_numeric, c.score_label, c.detail, c.recommendation, p.url
        FROM checks c JOIN pages p ON p.id = c.page_id
        WHERE c.run_id = ?
        """,
        (compare_run_id,),
    ).fetchall())
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        index[(_norm_url(r.get("url")), str(r.get("check_type") or ""))] = r
    return index


def _compute_rechecks(
    conn, recurring_run_id: int, baseline_run_id: int, compare_run_id: int | None
) -> dict[str, Any]:
    """Recheck every open baseline issue against the newest on-page run; persist rows
    + derived recurring tasks; return summary counts. No crawling (decision A1)."""
    baseline_tasks = _baseline_tasks(conn, baseline_run_id)
    rechecked = bool(compare_run_id) and compare_run_id != baseline_run_id
    index = _compare_index(conn, compare_run_id) if rechecked else {}

    counts = {"Fixed": 0, "Improved": 0, "Still Open": 0, "Declined": 0, "Not Rechecked": 0}

    for t in baseline_tasks:
        prev_status = str(t.get("issue") or "Needs Work")
        check_type = str(t.get("check_type") or "")
        url = t.get("url")
        cur = index.get((_norm_url(url), check_type)) if rechecked else None

        if not rechecked:
            result = "Not Rechecked"
            current_status = prev_status
            what_found = t.get("what_found") or "Not rechecked — no newer on-page audit to compare against."
            recommendation = t.get("recommendation")
            next_action = "Run a new On-Page audit, then re-run this recurring check to compare."
        elif cur is None:
            result = "Not Rechecked"
            current_status = "Not Found"
            what_found = "This page/check was not present in the latest on-page audit (page may be new, renamed or removed)."
            recommendation = t.get("recommendation")
            next_action = "Re-crawl the site to confirm this page still exists, then recheck."
        else:
            current_status = str(cur.get("status") or "")
            prev_h, cur_h = _hscore(prev_status), _hscore(current_status)
            if cur_h == 0:
                result = "Not Rechecked"
            elif cur_h >= 3 and prev_h < 3:
                result = "Fixed"
            elif cur_h > prev_h:
                result = "Improved"
            elif cur_h < prev_h:
                result = "Declined"
            else:
                result = "Still Open"
            what_found = cur.get("detail") or t.get("what_found")
            recommendation = cur.get("recommendation") or t.get("recommendation")
            next_action = {
                "Fixed": "Confirmed fixed — no further action needed.",
                "Improved": f"Improved but not fully healthy — continue: {recommendation or ''}".strip(),
                "Declined": f"Regressed since the baseline — prioritize: {recommendation or ''}".strip(),
                "Still Open": recommendation or "Apply the recommended fix, then recheck.",
                "Not Rechecked": "Re-run an on-page audit to compare.",
            }[result]

        counts[result] = counts.get(result, 0) + 1

        conn.execute(
            """
            INSERT INTO recurring_issue_rechecks (
                recurring_run_id, page_id, page_url, check_type, issue, previous_status,
                current_status, result, what_found, recommendation, priority, done, next_action
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                recurring_run_id, t.get("page_id"), url, check_type, prev_status, prev_status,
                current_status, result, what_found, recommendation, t.get("priority"),
                t.get("done") or "No", next_action,
            ),
        )

        # Everything that isn't confirmed fixed becomes a recurring task.
        if result != "Fixed":
            conn.execute(
                """
                INSERT INTO recurring_tasks (
                    recurring_run_id, task, category, page_url, priority, what_found,
                    recommendation, status, recheck_needed
                ) VALUES (?, ?, 'Issue Recheck', ?, ?, ?, ?, 'Open', ?)
                """,
                (
                    recurring_run_id,
                    f"{_ui().check_label(check_type)}: {result}",
                    url, t.get("priority"), what_found, recommendation,
                    "Yes" if result in ("Not Rechecked", "Improved") else "No",
                ),
            )

    total = sum(counts.values())
    still_need_work = counts["Still Open"] + counts["Declined"]
    summary = (
        f"Rechecked {total} previously-open issue(s) from the baseline audit against the "
        f"latest on-page audit. {counts['Fixed']} fixed, {counts['Improved']} improved, "
        f"{still_need_work} still need work, {counts['Not Rechecked']} could not be rechecked. "
        "Search Console, GA4, Trends and Blog Opportunity insights are not connected yet "
        "(coming in later phases)."
        if rechecked else
        f"Loaded {total} previously-open issue(s) from the baseline audit. No newer on-page "
        "audit exists yet, so nothing could be rechecked — run a new On-Page audit and re-run "
        "this recurring check to see Fixed / Still Open results."
    )

    conn.execute(
        """
        INSERT INTO recurring_report_summary (
            recurring_run_id, total_issues, fixed_count, still_open_count, improved_count,
            declined_count, not_rechecked_count, new_opportunities, executive_summary
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
        """,
        (
            recurring_run_id, total, counts["Fixed"], counts["Still Open"], counts["Improved"],
            counts["Declined"], counts["Not Rechecked"], summary,
        ),
    )
    return {"counts": counts, "total": total, "rechecked": rechecked, "summary": summary}


# --------------------------------------------------------------------------- #
# Search Console Query Check (Phase 2) — fetch at run time, store idempotently
# --------------------------------------------------------------------------- #
GSC_STORE_CAP = 300  # max query×page rows stored per recurring run (opportunities first)


def _run_gsc_check(conn, recurring_run_id: int, gsc_property: str | None, project_id: int | None = None,
                   start_date: str | None = None, end_date: str | None = None) -> dict[str, Any]:
    """Fetch Search Console query data and store it for this recurring run, creating
    recurring tasks ONLY for real opportunities. Idempotent per recurring_run_id
    (delete + reinsert) and fully failure-tolerant: any problem stores nothing and
    leaves the recurring run intact (the report then shows a clear banner)."""
    # Idempotent: clear any prior GSC rows/tasks for this run before (re)storing.
    try:
        conn.execute("DELETE FROM gsc_query_checks WHERE recurring_run_id = ?", (recurring_run_id,))
        conn.execute(
            "DELETE FROM recurring_tasks WHERE recurring_run_id = ? AND category = ?",
            (recurring_run_id, "Search Console"),
        )
    except Exception:
        pass

    # OAuth credentials when this website is connected via Google; else None (service account).
    creds = None
    if project_id is not None:
        try:
            from . import connections as _connections
            creds = _connections.resolve_credentials(conn, project_id, "gsc")
        except Exception:
            creds = None

    try:
        result = search_console_service.fetch_query_report(gsc_property, credentials=creds,
                                                           start_date=start_date, end_date=end_date)
    except Exception as e:  # adapter already guards; this is belt-and-suspenders
        return {"configured": False, "message": f"Search Console unavailable: {e}", "stored": 0, "tasks": 0}

    rows = result.get("rows") or []
    if not rows:
        return {"configured": result.get("configured", False), "message": result.get("message"), "stored": 0, "tasks": 0}

    # Opportunities first, then highest-impression queries; cap the stored set.
    rows_sorted = sorted(rows, key=lambda r: (0 if r.get("opportunity_type") else 1, -(int(r.get("impressions") or 0))))
    stored = tasks = 0
    for r in rows_sorted[:GSC_STORE_CAP]:
        conn.execute(
            """
            INSERT INTO gsc_query_checks (
                recurring_run_id, page_url, query, clicks, impressions, ctr, avg_position,
                opportunity_type, what_found, recommendation
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                recurring_run_id, r.get("page_url"), r.get("query"), int(r.get("clicks") or 0),
                int(r.get("impressions") or 0), float(r.get("ctr") or 0.0), float(r.get("avg_position") or 0.0),
                (r.get("opportunity_type") or None), r.get("what_found"), r.get("recommendation"),
            ),
        )
        stored += 1
        otype = r.get("opportunity_type") or ""
        if otype:
            priority = "High" if int(r.get("impressions") or 0) >= search_console_service.HIGH_IMPRESSIONS else "Medium"
            conn.execute(
                """
                INSERT INTO recurring_tasks (
                    recurring_run_id, task, category, page_url, priority, what_found,
                    recommendation, status, recheck_needed
                ) VALUES (?, ?, 'Search Console', ?, ?, ?, ?, 'Open', 'No')
                """,
                (
                    recurring_run_id, f"{otype}: {r.get('query')}", r.get("page_url"), priority,
                    r.get("what_found"), r.get("recommendation"),
                ),
            )
            tasks += 1
    return {"configured": True, "message": result.get("message"), "stored": stored, "tasks": tasks}


# --------------------------------------------------------------------------- #
# GA4 Behavior Check (Phase 3) — fetch at run time, store idempotently
# --------------------------------------------------------------------------- #
GA4_STORE_CAP = 300  # max page/landing rows stored per recurring run (weak pages first)


def _run_ga4_check(conn, recurring_run_id: int, ga4_property: str | None, project_id: int | None = None,
                   start_date: str | None = None, end_date: str | None = None) -> dict[str, Any]:
    """Fetch GA4 behavior data and store it for this recurring run, creating recurring
    tasks ONLY for real weak-behavior pages. Idempotent per recurring_run_id
    (delete + reinsert) and fully failure-tolerant: any problem stores nothing and
    leaves the recurring run intact (the report then shows a clear banner). Never writes
    the unused conversions column, and never fabricates traffic/conversions/revenue."""
    try:
        conn.execute("DELETE FROM ga4_behavior_checks WHERE recurring_run_id = ?", (recurring_run_id,))
        conn.execute(
            "DELETE FROM recurring_tasks WHERE recurring_run_id = ? AND category = ?",
            (recurring_run_id, "GA4"),
        )
    except Exception:
        pass

    creds = None
    if project_id is not None:
        try:
            from . import connections as _connections
            creds = _connections.resolve_credentials(conn, project_id, "ga4")
        except Exception:
            creds = None

    try:
        result = ga4_service.fetch_behavior_report(ga4_property, credentials=creds,
                                                   start_date=start_date, end_date=end_date)
    except Exception as e:  # adapter already guards; belt-and-suspenders
        return {"configured": False, "message": f"GA4 unavailable: {e}", "stored": 0, "tasks": 0}

    # Persist which dimension was used (landing page vs page) for the report label,
    # without a schema change — stored on the existing settings_json column.
    label = result.get("dimension_label")
    if label:
        try:
            row = row_to_dict(conn.execute(
                "SELECT settings_json FROM recurring_runs WHERE id = ?", (recurring_run_id,)
            ).fetchone()) or {}
            sj = json.loads(row.get("settings_json") or "{}")
            sj["ga4_dimension_label"] = label
            conn.execute("UPDATE recurring_runs SET settings_json = ? WHERE id = ?", (json.dumps(sj), recurring_run_id))
        except Exception:
            pass

    rows = result.get("rows") or []
    if not rows:
        return {"configured": result.get("configured", False), "message": result.get("message"), "stored": 0, "tasks": 0}

    # Weak pages first, then highest-traffic; cap the stored set.
    rows_sorted = sorted(rows, key=lambda r: (0 if r.get("weak_page_reason") else 1, -(int(r.get("sessions") or 0))))
    stored = tasks = 0
    for r in rows_sorted[:GA4_STORE_CAP]:
        er = r.get("engagement_rate")
        br = r.get("bounce_rate")
        aet = r.get("avg_engagement_time")
        conn.execute(
            """
            INSERT INTO ga4_behavior_checks (
                recurring_run_id, page_url, sessions, users, views, engagement_rate,
                bounce_rate, avg_engagement_time, weak_page_reason, what_found, recommendation
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                recurring_run_id, r.get("page_url"), int(r.get("sessions") or 0), int(r.get("users") or 0),
                int(r.get("views") or 0),
                (float(er) if er is not None else None),
                (float(br) if br is not None else None),
                (float(aet) if aet is not None else None),
                (r.get("weak_page_reason") or None), r.get("what_found"), r.get("recommendation"),
            ),
        )
        stored += 1
        reason = r.get("weak_page_reason") or ""
        if reason:
            priority = "High" if int(r.get("sessions") or 0) >= ga4_service.HIGH_SESSIONS else "Medium"
            conn.execute(
                """
                INSERT INTO recurring_tasks (
                    recurring_run_id, task, category, page_url, priority, what_found,
                    recommendation, status, recheck_needed
                ) VALUES (?, ?, 'GA4', ?, ?, ?, ?, 'Open', 'No')
                """,
                (
                    recurring_run_id, f"{reason}: {r.get('page_url')}", r.get("page_url"), priority,
                    r.get("what_found"), r.get("recommendation"),
                ),
            )
            tasks += 1
    return {"configured": True, "message": result.get("message"), "stored": stored, "tasks": tasks}


# --------------------------------------------------------------------------- #
# Blog Opportunities (Phase 5) — generate from stored GSC/GA4/audit evidence
# --------------------------------------------------------------------------- #
def _run_blog_check(conn, recurring_run_id: int, project_id: int, baseline_run_id: int | None) -> dict[str, Any]:
    """Generate + store blog opportunities for this run from already-stored evidence, and
    create 'Blog' recurring tasks ONLY for real opportunities. Idempotent per
    recurring_run_id; fully failure-tolerant (stores nothing on error)."""
    try:
        conn.execute("DELETE FROM blog_opportunities WHERE recurring_run_id = ?", (recurring_run_id,))
        conn.execute("DELETE FROM recurring_tasks WHERE recurring_run_id = ? AND category = ?", (recurring_run_id, "Blog"))
    except Exception:
        pass

    try:
        from . import blog_engine
        cands = blog_engine.generate(conn, recurring_run_id, project_id, baseline_run_id)
    except Exception as e:
        return {"configured": False, "message": f"Blog engine unavailable: {e}", "stored": 0, "tasks": 0}

    stored = tasks = 0
    for c in cands:
        conn.execute(
            """
            INSERT INTO blog_opportunities (
                recurring_run_id, blog_topic, target_keyword, source_of_opportunity, search_demand_evidence,
                suggested_title, suggested_outline, internal_links_to_add, suggested_anchor_text,
                external_link_suggestions, priority, what_found, recommendation, suggested_url, done,
                next_action, target_page
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                recurring_run_id, c.get("blog_topic"), c.get("target_keyword"), c.get("source"),
                c.get("search_demand_evidence"), c.get("suggested_title"), c.get("suggested_outline"),
                c.get("internal_links_to_add"), c.get("suggested_anchor_text"), c.get("external_link_suggestions"),
                c.get("priority"), c.get("search_demand_evidence"), c.get("recommendation"),
                c.get("suggested_url"), c.get("done") or "No", c.get("next_action"), c.get("target_page"),
            ),
        )
        stored += 1
        # Only High/Medium opportunities become tasks (keep the board focused on real action).
        if str(c.get("priority")) in ("High", "Medium"):
            conn.execute(
                """
                INSERT INTO recurring_tasks (
                    recurring_run_id, task, category, page_url, priority, what_found, recommendation,
                    status, recheck_needed
                ) VALUES (?, ?, 'Blog', ?, ?, ?, ?, 'Open', 'No')
                """,
                (
                    recurring_run_id, f"Blog: {c.get('blog_topic')}", c.get("suggested_url") or c.get("target_page"),
                    c.get("priority"), c.get("search_demand_evidence"), c.get("recommendation"),
                ),
            )
            tasks += 1
    return {"configured": True, "message": f"{stored} blog opportunities", "stored": stored, "tasks": tasks}


# --------------------------------------------------------------------------- #
# Routes — form
# --------------------------------------------------------------------------- #
@router.get("/projects/{project_id}/recurring/new", response_class=HTMLResponse)
def recurring_new_form(project_id: int, error: str = ""):
    A = _ui()
    with connect(DB_PATH) as conn:
        project = row_to_dict(conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone())
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        runs = _project_runs(conn, project_id)
        settings = _latest_run_settings(conn, project_id)
        from . import connections as _connections
        integrations = _connections.get_all_integrations(conn, project_id)
    return A.html_page(
        f"Recurring SEO · {A.site_name(project['domain'])}",
        _form_body(project, runs, settings, error, integrations),
    )


def _form_body(project: dict[str, Any], runs: list[dict[str, Any]], settings: dict[str, Any],
               error: str, integrations: dict[str, Any]) -> str:
    A = _ui()
    safe, site_name = A.safe, A.site_name
    pid = int(project["id"])
    err = (
        f"<div class='err' style='background:#fdecea;color:#b3261e;padding:10px;border-radius:6px'>{escape(error)}</div>"
        if error else ""
    )
    competitors = escape(", ".join(settings.get("competitor_suggestions") or []))
    kw_suggest = escape(", ".join(settings.get("keyword_suggestions") or []))
    niche = escape(str(project.get("website_niche") or settings.get("website_niche") or ""))
    description = escape(str(project.get("description") or settings.get("description") or ""))
    from . import connections as _connections
    conn_summary = _connections.summary_for_form(integrations, pid)

    if runs:
        opts = "".join(
            f"<option value='{int(r['id'])}'>Run {int(r['id'])} · {safe(r.get('created_at'))} · "
            f"{r.get('total_pages') or 0} pages · {r.get('open_tasks') or 0} open tasks</option>"
            for r in runs
        )
        baseline_field = (
            "<label class='fld'><span>Previous SEO Setup Report (on-page audit to load &amp; recheck) *</span>"
            f"<select name='baseline_run_id' required>{opts}</select></label>"
            "<p class='muted small'>Loads Website Health, Page Health, Keyword tasks and Readability tasks "
            "from this run, then rechecks its open issues against the newest on-page audit.</p>"
        )
        submit = "<button class='btn' type='submit' style='margin-top:10px'>Run recurring check now</button>"
    else:
        baseline_field = (
            "<div class='section' style='background:#fef6e3'>No on-page audit exists for this website yet. "
            f"<a href='/audits/new?project_id={pid}'>Run an On-Page audit first</a>, then start a recurring check.</div>"
        )
        submit = "<button class='btn' type='submit' disabled style='margin-top:10px;opacity:.5'>Run recurring check now</button>"

    return f"""
    <div class='page-head'><h1>Off-Page / Recurring SEO</h1>
      <a class='btn secondary' href='/projects/{pid}'>Cancel</a></div>
    <p class='muted'>Website: <strong>{safe(site_name(project['domain']))}</strong> · reuses this existing project.</p>
    {err}
    {conn_summary}
    <form method='post' action='/projects/{pid}/recurring/new' class='section' style='max-width:760px'>
      <div class='grid2'>
        <label class='fld'><span>Run type</span>
          <select name='run_type'>
            <option value='manual'>Manual run (now)</option>
            <option value='scheduled'>Scheduled recurring (planned — not executed yet)</option>
          </select></label>
        <label class='fld'><span>Schedule frequency (planned)</span>
          <select name='schedule_frequency'>
            <option value='weekly'>Weekly</option>
            <option value='monthly' selected>Monthly</option>
            <option value='custom'>Custom (later)</option>
          </select></label>
      </div>
      <div class='grid2'>
        <label class='fld'><span>Search Console / GA4 date range</span>
          <select name='date_preset' onchange="var c=document.getElementById('customdates');if(c)c.style.display=this.value==='custom'?'flex':'none'">
            <option value='last_28' selected>Last 28 days</option>
            <option value='yesterday'>Yesterday</option>
            <option value='last_7'>Last 7 days</option>
            <option value='last_90'>Last 90 days</option>
            <option value='custom'>Custom range…</option>
          </select></label>
        <label class='fld'><span>Custom range (used only if “Custom” is selected)</span>
          <span id='customdates' style='display:none;gap:6px'>
            <input type='date' name='date_start'> <input type='date' name='date_end'></span></label>
      </div>
      <p class='muted small'>Search Console &amp; GA4 data are fetched for this range at run time; Blog Opportunities use the same range.</p>
      {baseline_field}
      <label class='fld'><span>Optional notes</span><textarea name='notes' rows='3'></textarea></label>
      <details class='tree' style='margin-top:6px'>
        <summary>Advanced context (optional — prefilled from the website profile)</summary>
        <div class='grid2' style='margin-top:8px'>
          <label class='fld'><span>Website Niche</span><input name='website_niche' value='{niche}'></label>
          <label class='fld'><span>Description</span><input name='description' value='{description}'></label>
        </div>
        <div class='grid2'>
          <label class='fld'><span>Competitor suggestions (comma separated)</span><input name='competitor_suggestions' value='{competitors}'></label>
          <label class='fld'><span>Keyword suggestions (comma separated)</span><input name='keyword_suggestions' value='{kw_suggest}'></label>
        </div>
      </details>
      {submit}
    </form>
    """


@router.post("/projects/{project_id}/recurring/new")
def recurring_create(
    project_id: int,
    request: Request,
    baseline_run_id: str = Form(""),
    website_niche: str = Form(""),
    description: str = Form(""),
    competitor_suggestions: str = Form(""),
    keyword_suggestions: str = Form(""),
    run_type: str = Form("manual"),
    schedule_frequency: str = Form("monthly"),
    date_preset: str = Form("last_28"),
    date_start: str = Form(""),
    date_end: str = Form(""),
    notes: str = Form(""),
):
    with connect(DB_PATH) as conn:
        project = row_to_dict(conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone())
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        if not baseline_run_id.strip().isdigit():
            return RedirectResponse(
                f"/projects/{project_id}/recurring/new?error=Select+a+previous+on-page+audit+to+recheck.",
                status_code=303,
            )
        baseline = int(baseline_run_id)
        # Baseline must belong to this project.
        owns = conn.execute(
            "SELECT id FROM runs WHERE id = ? AND project_id = ?", (baseline, project_id)
        ).fetchone()
        if not owns:
            raise HTTPException(status_code=400, detail="Selected audit does not belong to this website.")

        compare = _latest_run_id(conn, project_id)
        # Phase 4: use the website's saved connections — no manual property typing.
        from . import connections as _connections
        ints = _connections.get_all_integrations(conn, project_id)
        gsc_property = (ints.get("gsc") or {}).get("property_value") or None
        ga4_property = (ints.get("ga4") or {}).get("property_value") or None
        user = getattr(request.state, "user", None)
        owner_id = int(user["id"]) if user else None
        date_range = _resolve_date_range(date_preset, date_start, date_end)
        settings = {
            "competitor_suggestions": _split_list(competitor_suggestions),
            "keyword_suggestions": _split_list(keyword_suggestions),
            "run_type": run_type,
            "schedule_frequency": schedule_frequency,
            # Phase 5 metadata only: which credential mode each connector used (for the badge).
            "gsc_auth_mode": (ints.get("gsc") or {}).get("auth_mode"),
            "ga4_auth_mode": (ints.get("ga4") or {}).get("auth_mode"),
            # Phase 6.1: resolved GSC/GA4 date range used for this run.
            "date_preset": date_range["preset"],
            "date_start": date_range["start"],
            "date_end": date_range["end"],
            "date_label": date_range["label"],
            "date_notice": date_range["notice"],
        }
        recurring_run_id = insert_returning_id(
            conn,
            """
            INSERT INTO recurring_runs (
                project_id, baseline_run_id, compare_run_id, status, run_type, schedule_frequency,
                website_niche, description, competitor_suggestions, keyword_suggestions,
                gsc_property, ga4_property, notes, settings_json, created_by_user_id, completed_at
            ) VALUES (?, ?, ?, 'complete', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                project_id, baseline, compare, run_type, schedule_frequency,
                website_niche or None, description or None,
                json.dumps(settings["competitor_suggestions"]), json.dumps(settings["keyword_suggestions"]),
                gsc_property or None, ga4_property or None, notes or None,
                json.dumps(settings), owner_id, time.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
        _compute_rechecks(conn, recurring_run_id, baseline, compare)
        try:
            _run_gsc_check(conn, recurring_run_id, gsc_property or None, project_id=project_id,
                           start_date=date_range["start"], end_date=date_range["end"])
        except Exception:
            pass  # Search Console must never break recurring-run creation
        try:
            _run_ga4_check(conn, recurring_run_id, ga4_property or None, project_id=project_id,
                           start_date=date_range["start"], end_date=date_range["end"])
        except Exception:
            pass  # GA4 must never break recurring-run creation
        try:
            _run_blog_check(conn, recurring_run_id, project_id, baseline)
        except Exception:
            pass  # Blog Opportunities must never break recurring-run creation
        conn.commit()
    return RedirectResponse(f"/recurring-runs/{recurring_run_id}", status_code=303)


# --------------------------------------------------------------------------- #
# Routes — final report
# --------------------------------------------------------------------------- #
def _load_recurring(conn, rid: int) -> dict[str, Any]:
    rr = row_to_dict(conn.execute(
        """
        SELECT rr.*, p.domain, p.id AS pid
        FROM recurring_runs rr JOIN projects p ON p.id = rr.project_id
        WHERE rr.id = ?
        """,
        (rid,),
    ).fetchone())
    if not rr:
        raise HTTPException(status_code=404, detail="Recurring run not found")
    rr["summary"] = row_to_dict(conn.execute(
        "SELECT * FROM recurring_report_summary WHERE recurring_run_id = ?", (rid,)
    ).fetchone()) or {}
    rr["rechecks"] = rows_to_dicts(conn.execute(
        "SELECT * FROM recurring_issue_rechecks WHERE recurring_run_id = ? ORDER BY id", (rid,)
    ).fetchall())
    rr["tasks"] = rows_to_dicts(conn.execute(
        "SELECT * FROM recurring_tasks WHERE recurring_run_id = ? ORDER BY id", (rid,)
    ).fetchall())
    return rr


def _baseline_loaded_block(conn, rr: dict[str, Any]) -> str:
    """Part 4 — what was loaded from the previous on-page audit."""
    A = _ui()
    safe, SECTION_MAP, check_label = A.safe, A.SECTION_MAP, A.check_label
    baseline = rr.get("baseline_run_id")
    if not baseline:
        return ""
    summ = row_to_dict(conn.execute(
        "SELECT * FROM run_summary WHERE run_id = ?", (baseline,)
    ).fetchone()) or {}
    tasks = rows_to_dicts(conn.execute(
        "SELECT check_type FROM tasks WHERE run_id = ?", (baseline,)
    ).fetchall())
    keyword_n = sum(1 for t in tasks if SECTION_MAP.get(str(t.get("check_type"))) == "Keyword Check")
    read_n = sum(1 for t in tasks if SECTION_MAP.get(str(t.get("check_type"))) == "Readability")

    def card(label: str, value: Any) -> str:
        return f"<div class='card'><strong>{escape(label)}</strong><span class='kpi'>{safe(value)}</span></div>"

    return f"""
    <div class='section'>
      <div class='section-header'><h3>Loaded from previous on-page audit</h3>
        <a class='btn small secondary' href='/runs/{int(baseline)}'>Open baseline report</a></div>
      <p class='muted small'>Website Health, Page Health, Keyword tasks and Readability tasks loaded from baseline Run {int(baseline)}.</p>
      <div class='cards'>
        {card('Pages (Website Health)', summ.get('total_pages') or 0)}
        {card('Healthy pages', summ.get('healthy_count') or 0)}
        {card('Needs work', summ.get('needs_work_count') or 0)}
        {card('Critical', summ.get('critical_count') or 0)}
        {card('Open tasks', summ.get('open_tasks') or 0)}
        {card('Keyword tasks', keyword_n)}
        {card('Readability tasks', read_n)}
        {card('Avg readability', summ.get('avg_readability_score') if summ.get('avg_readability_score') is not None else 'Not Available')}
      </div>
    </div>
    """


def _connector_section(title: str, fetch_result: dict[str, Any], future_note: str) -> str:
    """Part 6/7/8/9 scaffolding — render real rows when configured, else a clear banner."""
    A = _ui()
    safe = A.safe
    if not fetch_result.get("configured"):
        return f"""
        <div class='section'>
          <div class='section-header'><h3>{escape(title)}</h3><span class='pill NotAvailable'>Connector not configured</span></div>
          <p class='muted'>{safe(fetch_result.get('message'))}</p>
          <p class='muted small'>{escape(future_note)}</p>
        </div>
        """
    return f"""
    <div class='section'>
      <div class='section-header'><h3>{escape(title)}</h3><span class='pill Healthy'>Connected</span></div>
      <p class='muted'>{safe(fetch_result.get('message'))}</p>
    </div>
    """


def _count_opportunities(conn, rid: int) -> dict[str, int]:
    """Combined opportunity count for the Overview card: GSC opportunities + GA4 weak pages
    + Blog opportunities stored for this run. Defensive (0 on any missing table)."""
    def cnt(sql: str) -> int:
        try:
            return (row_to_dict(conn.execute(sql, (rid,)).fetchone()) or {}).get("c") or 0
        except Exception:
            return 0
    g = cnt("SELECT COUNT(*) AS c FROM gsc_query_checks WHERE recurring_run_id=? AND opportunity_type IS NOT NULL AND opportunity_type<>''")
    a = cnt("SELECT COUNT(*) AS c FROM ga4_behavior_checks WHERE recurring_run_id=? AND weak_page_reason IS NOT NULL AND weak_page_reason<>''")
    b = cnt("SELECT COUNT(*) AS c FROM blog_opportunities WHERE recurring_run_id=?")
    return {"gsc": g, "ga4": a, "blog": b, "total": g + a + b}


def _auth_badge(rr: dict[str, Any], key: str) -> str:
    """Badge showing which credential mode this run used (Phase 5 metadata in settings_json).
    Empty string for old runs that predate the metadata — so they render normally."""
    try:
        sj = json.loads(rr.get("settings_json") or "{}")
    except Exception:
        sj = {}
    mode = sj.get(key)
    if mode == "oauth":
        return "<span class='pill Healthy'>Connected via Google OAuth</span>"
    if mode in ("manual", "service_account"):
        return "<span class='pill'>Service account / manual fallback</span>"
    return ""


def _gsc_section(conn, rr: dict[str, Any]) -> str:
    """Render the Search Console Query Check from the rows stored for this run. Never
    fetches live (deterministic, no repeated API calls); shows an honest banner when
    there is no stored data."""
    A = _ui()
    safe, filter_bar = A.safe, A.filter_bar
    rid = int(rr["id"])
    dr_inline = _date_range_of(rr)["inline"]
    rows = rows_to_dicts(conn.execute(
        "SELECT * FROM gsc_query_checks WHERE recurring_run_id = ? ORDER BY impressions DESC, id",
        (rid,),
    ).fetchall())

    if not rows:
        prop = str(rr.get("gsc_property") or "").strip()
        if not prop:
            msg = ("No Search Console property was set on this recurring run. Add one on the recurring "
                   "form and run again to pull query data.")
        elif search_console_service.is_configured():
            msg = ("Connected, but no Search Console data was stored for this run. The property may have no "
                   f"data for {dr_inline}, the service account may lack access to it, or the API was "
                   "unavailable when the run executed — re-run the recurring check to retry.")
        else:
            msg = search_console_service.status_message()
        return f"""
        <div class='section'>
          <div class='section-header'><h3>Search Console Query Check</h3>
            <span class='pill NotAvailable'>Connector not configured / no data</span></div>
          <p class='empty-note'>{safe(msg)}</p>
          <p class='muted small'>When available, metrics are Clicks · Impressions · CTR · Average Position.
            Search Console does not provide monthly search volume.</p>
        </div>
        """

    # --- rows exist: success summary + opportunities (with tasks) + early signals
    total_queries = len(rows)
    total_impr = sum(int(r.get("impressions") or 0) for r in rows)
    total_clicks = sum(int(r.get("clicks") or 0) for r in rows)
    threshold = getattr(search_console_service, "MIN_IMPRESSIONS_STRIKING", 30)

    opportunities = [r for r in rows if r.get("opportunity_type")]
    early = [r for r in rows if not r.get("opportunity_type")]
    low = sum(1 for r in opportunities if r.get("opportunity_type") == "Low CTR")
    sd = sum(1 for r in opportunities if r.get("opportunity_type") == "Striking distance")
    can = sum(1 for r in opportunities if r.get("opportunity_type") == "Cannibalization")

    def card(label: str, value: Any) -> str:
        return f"<div class='card'><strong>{escape(label)}</strong><span class='kpi' style='font-size:20px'>{safe(value)}</span></div>"

    def page_cell(page: str) -> str:
        return (
            f"<a href='{escape(page)}' target='_blank' rel='noopener' title='{escape(page)}'>{safe((urlparse(page).path or '/')[:60])}</a>"
            if page else "—"
        )

    def opp_pill(o: str) -> str:
        return {"Cannibalization": "Critical", "Striking distance": "NeedsWork", "Low CTR": "NeedsWork"}.get(o or "", "Healthy")

    def opp_tag(o: str) -> str:
        return {"Low CTR": "lowctr", "Striking distance": "striking", "Cannibalization": "cannibalization"}.get(o or "", "noopp")

    # Success summary (rows exist).
    summary = f"""
      <p class='muted'><strong>Real Search Console data loaded.</strong> Queries by page over {dr_inline} —
        metrics are Clicks · Impressions · CTR · Average Position (Search Console does not provide monthly search volume).</p>
      <div class='cards'>
        {card('Total queries', f'{total_queries:,}')}
        {card('Total impressions', f'{total_impr:,}')}
        {card('Total clicks', f'{total_clicks:,}')}
        {card('Date range', 'Last 28 days')}
      </div>
    """

    # Opportunities (each made a recurring task) — or a clear explanation when none qualified.
    if opportunities:
        orows = ""
        for r in opportunities:
            o = str(r.get("opportunity_type") or "")
            ctr = float(r.get("ctr") or 0.0)
            pos = float(r.get("avg_position") or 0.0)
            orows += (
                f"<tr class='frow' data-f='{opp_tag(o)}'>"
                f"<td>{page_cell(str(r.get('page_url') or ''))}</td>"
                f"<td>{safe(r.get('query'))}</td>"
                f"<td>{safe(int(r.get('clicks') or 0))}</td>"
                f"<td>{safe(int(r.get('impressions') or 0))}</td>"
                f"<td>{ctr * 100:.1f}%</td>"
                f"<td>{pos:.1f}</td>"
                f"<td><span class='pill {opp_pill(o)}'>{safe(o)}</span></td>"
                f"<td>{safe(r.get('what_found'))}</td>"
                f"<td>{safe(r.get('recommendation'))}</td></tr>"
            )
        opp_filters = [("all", "All"), ("lowctr", "Low CTR"), ("striking", "Striking distance"), ("cannibalization", "Cannibalization")]
        opp_block = f"""
      <div class='section-header' style='margin:14px 0 6px'><strong style='font-size:15px'>Opportunities</strong>
        <span class='pill'>{len(opportunities)} · {low} low-CTR · {sd} striking · {can} cannibalization</span></div>
      {filter_bar('gscopp', opp_filters)}
      <div class='tablewrap'><table id='gscopp'><tr><th>Page URL</th><th>Query</th><th>Clicks</th><th>Impressions</th><th>CTR</th>
        <th>Average Position</th><th>Opportunity Type</th><th>What We Found</th><th>Recommendation</th></tr>{orows}</table></div>
        """
    else:
        opp_block = f"""
      <div style='background:#fef6e3;border-radius:8px;padding:12px 14px;margin:14px 0'>
        <p style='margin:0 0 4px'><strong>No qualified opportunities met the minimum thresholds yet.</strong></p>
        <p class='muted' style='margin:0'>Most queries have low impressions, so no tasks were created to avoid noisy
          recommendations. The queries are listed below as early signals (informational only).</p>
      </div>
        """

    main_section = f"""
    <div class='section'>
      <div class='section-header'><h3>Search Console Query Check</h3>
        <span style='display:flex;gap:8px;align-items:center;flex-wrap:wrap'>{_auth_badge(rr, 'gsc_auth_mode')}<span class='pill Healthy'>Real data · {len(opportunities)} opportunities</span>{_export_btn(rid, 'gsc-opportunities')}</span></div>
      {summary}
      {opp_block}
    </div>
    """

    # Early signals — informational only; never produces recurring tasks. First 20 shown.
    early_section = ""
    if early:
        cap = 20
        srows = ""
        for i, r in enumerate(early):
            ctr = float(r.get("ctr") or 0.0)
            pos = float(r.get("avg_position") or 0.0)
            extra = " morerow" if i >= cap else ""
            hide = " style='display:none'" if i >= cap else ""
            srows += (
                f"<tr class='frow{extra}'{hide}>"
                f"<td>{page_cell(str(r.get('page_url') or ''))}</td>"
                f"<td>{safe(r.get('query'))}</td>"
                f"<td>{safe(int(r.get('clicks') or 0))}</td>"
                f"<td>{safe(int(r.get('impressions') or 0))}</td>"
                f"<td>{ctr * 100:.1f}%</td>"
                f"<td>{pos:.1f}</td></tr>"
            )
        more_btn = (f"<button class='btn small secondary' style='margin-top:8px' onclick=\"toggleMore(this,'gscearly')\">Show all ({len(early)})</button>"
                    if len(early) > cap else "")
        early_section = f"""
    <div class='section'>
      <div class='section-header'><h3>Early signals</h3>
        <span style='display:flex;gap:8px;align-items:center;flex-wrap:wrap'><span class='pill NotAvailable'>Informational · low confidence · no tasks</span>{_export_btn(rid, 'gsc-early')}</span></div>
      <p class='muted small'>Queries that didn't meet the opportunity thresholds (most have low impressions, under
        {threshold} in {dr_inline}). Showing first {min(cap, len(early))} of {len(early)} — no tasks, no search volume implied.</p>
      <div class='tablewrap'><table id='gscearly'><tr><th>Page URL</th><th>Query</th><th>Clicks</th><th>Impressions</th><th>CTR</th><th>Average Position</th></tr>{srows}</table></div>
      {more_btn}
    </div>
    """

    return main_section + early_section


def _ga4_section(conn, rr: dict[str, Any]) -> str:
    """Render GA4 Behavior Insights from the rows stored for this run. Never fetches
    live; shows an honest banner when there is no stored data. Engagement and bounce
    rates are shown as percentages (GA4 returns 0–1 fractions); average engagement time
    is labeled per session. No conversions/revenue are shown."""
    A = _ui()
    safe, filter_bar = A.safe, A.filter_bar
    rid = int(rr["id"])
    dr_inline = _date_range_of(rr)["inline"]
    rows = rows_to_dicts(conn.execute(
        "SELECT * FROM ga4_behavior_checks WHERE recurring_run_id = ? ORDER BY sessions DESC, id",
        (rid,),
    ).fetchall())

    if not rows:
        prop = str(rr.get("ga4_property") or "").strip()
        if not prop:
            msg = ("No GA4 property was set on this recurring run. Add one (properties/123456789) on the "
                   "recurring form and run again to pull behavior data.")
        elif ga4_service.is_configured():
            msg = ("Connected, but no GA4 behavior data was stored for this run. The property may have no data "
                   f"for {dr_inline}, the service account may lack access to it, or the API was unavailable "
                   "when the run executed — re-run the recurring check to retry.")
        else:
            msg = ga4_service.status_message()
        return f"""
        <div class='section'>
          <div class='section-header'><h3>GA4 Behavior Insights</h3>
            <span class='pill NotAvailable'>Connector not configured / no data</span></div>
          <p class='empty-note'>{safe(msg)}</p>
          <p class='muted small'>When available, metrics are Sessions · Users · Views · Engagement rate ·
            Bounce rate · Average engagement time per session. No conversions or revenue are pulled.</p>
        </div>
        """

    total_sessions = sum(int(r.get("sessions") or 0) for r in rows)
    total_users = sum(int(r.get("users") or 0) for r in rows)
    total_views = sum(int(r.get("views") or 0) for r in rows)

    try:
        sj = json.loads(rr.get("settings_json") or "{}")
    except Exception:
        sj = {}
    dim_label = sj.get("ga4_dimension_label")
    if dim_label == "landing page":
        scope, scope_note = "Landing-page behavior", ""
    elif dim_label == "page":
        scope, scope_note = "Page behavior", " (landing-page dimension unavailable — fell back to page paths)"
    else:
        scope, scope_note = "Behavior", ""

    weak = [r for r in rows if r.get("weak_page_reason")]
    early = [r for r in rows if not r.get("weak_page_reason")]

    def card(label: str, value: Any) -> str:
        return f"<div class='card'><strong>{escape(label)}</strong><span class='kpi' style='font-size:20px'>{safe(value)}</span></div>"

    def page_cell(p: str) -> str:
        return safe((str(p or "")[:80]) or "—")

    def pct(v: Any) -> str:
        return f"{float(v) * 100:.1f}%" if v is not None else "—"

    def secs(v: Any) -> str:
        return f"{float(v):.0f}s" if v is not None else "—"

    def weak_pill(_: str) -> str:
        return "NeedsWork"

    def weak_tag(reason: str) -> str:
        return {"High traffic, low engagement": "hightraffic", "High views, poor engagement": "highviews",
                "Weak landing page": "weaklanding"}.get(reason or "", "")

    summary = f"""
      <p class='muted'><strong>Real GA4 behavior data loaded.</strong> {escape(scope)} over {dr_inline}{escape(scope_note)} —
        metrics are Sessions · Users · Views · Engagement rate · Bounce rate · Average engagement time per session
        (no conversions or revenue are pulled).</p>
      <div class='cards'>
        {card('Total sessions', f'{total_sessions:,}')}
        {card('Total users', f'{total_users:,}')}
        {card('Total views', f'{total_views:,}')}
        {card('Date range', 'Last 28 days')}
      </div>
    """

    if weak:
        wrows = ""
        for r in weak:
            reason = str(r.get("weak_page_reason") or "")
            wrows += (
                f"<tr class='frow' data-f='{weak_tag(reason)}'>"
                f"<td>{page_cell(r.get('page_url'))}</td>"
                f"<td>{safe(int(r.get('sessions') or 0))}</td>"
                f"<td>{safe(int(r.get('users') or 0))}</td>"
                f"<td>{safe(int(r.get('views') or 0))}</td>"
                f"<td>{pct(r.get('engagement_rate'))}</td>"
                f"<td>{pct(r.get('bounce_rate'))}</td>"
                f"<td>{secs(r.get('avg_engagement_time'))}</td>"
                f"<td><span class='pill {weak_pill(reason)}'>{safe(reason)}</span></td>"
                f"<td>{safe(r.get('what_found'))}</td>"
                f"<td>{safe(r.get('recommendation'))}</td></tr>"
            )
        weak_filters = [("all", "All"), ("hightraffic", "High traffic"), ("highviews", "High views"), ("weaklanding", "Weak landing")]
        weak_block = f"""
      <div class='section-header' style='margin:14px 0 6px'><strong style='font-size:15px'>Weak pages</strong>
        <span class='pill'>{len(weak)} weak · each becomes a task</span></div>
      {filter_bar('ga4weak', weak_filters)}
      <div class='tablewrap'><table id='ga4weak'><tr><th>Page</th><th>Sessions</th><th>Users</th><th>Views</th><th>Engagement Rate</th>
        <th>Bounce Rate</th><th>Avg Eng. Time/Session</th><th>Weak Page Reason</th><th>What We Found</th><th>Recommendation</th></tr>{wrows}</table></div>
        """
    else:
        weak_block = """
      <div style='background:#fef6e3;border-radius:8px;padding:12px 14px;margin:14px 0'>
        <p style='margin:0 0 4px'><strong>No weak-behavior pages crossed the minimum thresholds yet.</strong></p>
        <p class='muted' style='margin:0'>Pages either have healthy engagement or too little traffic to judge, so no
          tasks were created to avoid noisy recommendations. The pages are listed below as informational only.</p>
      </div>
        """

    ga4_main = f"""
    <div class='section'>
      <div class='section-header'><h3>GA4 Behavior Insights</h3>
        <span style='display:flex;gap:8px;align-items:center;flex-wrap:wrap'>{_auth_badge(rr, 'ga4_auth_mode')}<span class='pill Healthy'>Real data · {len(weak)} weak pages</span>{_export_btn(rid, 'ga4-weak')}</span></div>
      {summary}
      {weak_block}
    </div>
    """

    ga4_early = ""
    if early:
        cap = 20
        erows = ""
        for i, r in enumerate(early):
            extra = " morerow" if i >= cap else ""
            hide = " style='display:none'" if i >= cap else ""
            erows += (
                f"<tr class='frow{extra}'{hide}>"
                f"<td>{page_cell(r.get('page_url'))}</td>"
                f"<td>{safe(int(r.get('sessions') or 0))}</td>"
                f"<td>{safe(int(r.get('users') or 0))}</td>"
                f"<td>{safe(int(r.get('views') or 0))}</td>"
                f"<td>{pct(r.get('engagement_rate'))}</td>"
                f"<td>{pct(r.get('bounce_rate'))}</td>"
                f"<td>{secs(r.get('avg_engagement_time'))}</td></tr>"
            )
        more_btn = (f"<button class='btn small secondary' style='margin-top:8px' onclick=\"toggleMore(this,'ga4early')\">Show all ({len(early)})</button>"
                    if len(early) > cap else "")
        ga4_early = f"""
    <div class='section'>
      <div class='section-header'><h3>GA4 — other pages</h3>
        <span style='display:flex;gap:8px;align-items:center;flex-wrap:wrap'><span class='pill NotAvailable'>Informational · low confidence · no tasks</span>{_export_btn(rid, 'ga4-other')}</span></div>
      <p class='muted small'>Pages that didn't trigger a weak-behavior signal (most have low traffic, under
        {ga4_service.MIN_SESSIONS} sessions in {dr_inline}). Showing first {min(cap, len(early))} of {len(early)} —
        no tasks, no conversions/revenue implied.</p>
      <div class='tablewrap'><table id='ga4early'><tr><th>Page</th><th>Sessions</th><th>Users</th><th>Views</th><th>Engagement Rate</th>
        <th>Bounce Rate</th><th>Avg Eng. Time/Session</th></tr>{erows}</table></div>
      {more_btn}
    </div>
    """

    return ga4_main + ga4_early


def _blog_section(conn, rr: dict[str, Any]) -> str:
    """Render Blog Opportunities as readable cards/accordions from the rows stored for this
    run (Phase 5.1). Honest empty states; never recomputes or calls any API at render time.
    Proposed URLs are shown as labels (not live links); existing pages stay clickable."""
    A = _ui()
    safe = A.safe
    rid = int(rr["id"])
    rows = rows_to_dicts(conn.execute(
        "SELECT * FROM blog_opportunities WHERE recurring_run_id = ? "
        "ORDER BY CASE priority WHEN 'High' THEN 1 WHEN 'Medium' THEN 2 ELSE 3 END, id", (rid,)).fetchall())

    if not rows:
        gsc_n = (row_to_dict(conn.execute("SELECT COUNT(*) AS c FROM gsc_query_checks WHERE recurring_run_id=?", (rid,)).fetchone()) or {}).get("c") or 0
        ga4_n = (row_to_dict(conn.execute("SELECT COUNT(*) AS c FROM ga4_behavior_checks WHERE recurring_run_id=?", (rid,)).fetchone()) or {}).get("c") or 0
        msg = ("Connect Search Console or GA4 to generate data-backed blog opportunities."
               if not gsc_n and not ga4_n
               else "No Blog Opportunities generated from the available GSC, GA4, and audit evidence yet.")
        return f"""
        <div class='section'>
          <div class='section-header'><h3>Blog Opportunities</h3><span class='pill NotAvailable'>None</span></div>
          <p class='empty-note'>{safe(msg)}</p>
        </div>
        """

    def src_token(s: str) -> str:
        return {"GSC": "gsc", "GA4": "ga4", "Audit": "audit", "Mixed": "mixed"}.get(str(s or ""), "other")

    def pri_pill(p: str) -> str:
        return {"High": "Critical", "Medium": "NeedsWork", "Low": "Healthy"}.get(str(p or ""), "NotAvailable")

    def card(label: str, value: Any) -> str:
        return f"<div class='card'><strong>{escape(label)}</strong><span class='kpi'>{safe(value)}</span></div>"

    def trunc(t: Any, n: int) -> str:
        t = str(t or "")
        return safe(t[:n] + ("…" if len(t) > n else ""))

    total = len(rows)
    high = sum(1 for r in rows if r.get("priority") == "High")
    gsc_b = sum(1 for r in rows if str(r.get("source_of_opportunity")) in ("GSC", "Mixed"))
    ga4_b = sum(1 for r in rows if str(r.get("source_of_opportunity")) in ("GA4", "Mixed"))
    audit_b = sum(1 for r in rows if str(r.get("source_of_opportunity")) in ("Audit", "Mixed"))

    cards_html = ""
    for r in rows:
        pr = str(r.get("priority") or "")
        src = str(r.get("source_of_opportunity") or "")
        proposed = str(r.get("suggested_url") or "")
        existing = str(r.get("target_page") or "")
        existing_cell = (f"<a href='{escape(existing)}' target='_blank' rel='noopener'>{safe(urlparse(existing).path or '/')}</a>"
                         if existing.startswith("http") else "<span class='muted'>—</span>")
        brief_html = safe(r.get("suggested_outline") or "").replace("\n", "<br>")
        cards_html += f"""
      <div class='bcard frow' data-f='{str(pr).lower()} {src_token(src)}'>
        <div class='bcard-head'>
          <span class='pill {pri_pill(pr)}'>{safe(pr)}</span>
          <span class='pill'>{safe(src)}</span>
          <strong class='bcard-topic'>{safe(r.get('blog_topic'))}</strong>
        </div>
        <div class='bcard-sub'><span class='muted'>Target:</span> {safe(r.get('target_keyword'))}
          &nbsp;·&nbsp; <span class='muted'>Proposed URL:</span> <code>{safe(proposed)}</code></div>
        <p class='bcard-ev'>{trunc(r.get('search_demand_evidence'), 180)}</p>
        <p class='bcard-next'><span class='muted'>Next:</span> {trunc(r.get('next_action'), 130)}</p>
        <details>
          <summary>Show details / brief</summary>
          <div class='bdl'><strong>Why this opportunity:</strong> {safe(r.get('recommendation'))}</div>
          <div class='bdl'><strong>Full supporting evidence:</strong> {safe(r.get('search_demand_evidence'))}</div>
          <div class='bdl'><strong>Existing page:</strong> {existing_cell}
            &nbsp;&nbsp;<strong>Proposed URL:</strong> <code>{safe(proposed)}</code>
            <span class='muted small'>(proposed — not a live page)</span></div>
          <div class='bdl'><strong>Internal links to add:</strong> {safe(r.get('internal_links_to_add'))}</div>
          <div class='bdl'><strong>Suggested anchor text:</strong> {safe(r.get('suggested_anchor_text'))}</div>
          <div class='bdl'><strong>Content brief / outline:</strong></div>
          <div class='bbrief'>{brief_html}</div>
          <div class='bdl'><strong>Detailed next action:</strong> {safe(r.get('next_action'))}</div>
        </details>
      </div>"""

    chips = [("all", "All"), ("high", "High"), ("medium", "Medium"), ("low", "Low"),
             ("gsc", "GSC"), ("ga4", "GA4"), ("audit", "Audit"), ("mixed", "Mixed")]

    def _chip_count(v: str) -> int:
        # mirror the client-side blogFilter token match so counts always agree with what filters
        if v == "all":
            return total
        n = 0
        for r in rows:
            tok = " " + str(r.get("priority") or "").lower() + " " + src_token(str(r.get("source_of_opportunity") or "")) + " "
            if tok.find(" " + v + " ") >= 0:
                n += 1
        return n

    fbar = "".join(
        f"<button class='{'active' if v == 'all' else ''}' data-v='{v}' onclick=\"blogFilter(this,'{v}')\">{escape(l)}<span class='chipcnt'>{_chip_count(v)}</span></button>"
        for v, l in chips
    )
    style = """
    <style>
    .bcard{border:1px solid #e6e9ef;border-radius:12px;padding:14px 16px;margin:12px 0;background:#fff;box-shadow:0 1px 3px rgba(16,24,40,.06)}
    .bcard-head{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-bottom:4px}
    .bcard-topic{font-size:15px}
    .bcard-sub{font-size:13px;color:#3a4253;margin:2px 0 8px}
    .bcard-ev{margin:0 0 6px;font-size:14px}
    .bcard-next{margin:0;font-size:13px;color:#3a4253}
    .bcard details{margin-top:10px}
    .bcard summary{cursor:pointer;font-weight:600;color:#0b57d0;font-size:13px}
    .bcard .bdl{margin:8px 0;font-size:13px}
    .bcard .bbrief{white-space:pre-wrap;background:#f7f9fc;border-radius:8px;padding:10px 12px;font-size:13px;margin:6px 0}
    .bcard code{background:#eef1f6;padding:1px 6px;border-radius:4px;font-size:12px}
    </style>
    """
    return f"""
    <div class='section'>
      <div class='section-header'><h3>Blog Opportunities</h3>
        <span style='display:flex;gap:8px;align-items:center;flex-wrap:wrap'><span class='pill Healthy'>{total} opportunities</span>{_export_btn(rid, 'blog')}</span></div>
      <p class='muted small'>Generated from real Search Console, GA4 and on-page audit evidence stored for this run.
        Briefs are SEO outlines for a writer — not auto-generated articles. No search volume is invented.</p>
      <div class='cards'>
        {card('Total', total)}
        {card('High priority', high)}
        {card('GSC-based', gsc_b)}
        {card('GA4-based', ga4_b)}
        {card('Audit-based', audit_b)}
      </div>
      <div class='fbar' id='blogfbar'>{fbar}</div>
      {style}
      {cards_html}
    </div>
    """


@router.get("/recurring-runs/{rid}", response_class=HTMLResponse)
def recurring_report(rid: int):
    A = _ui()
    safe, status_class, filter_bar, check_label, site_name = (
        A.safe, A.status_class, A.filter_bar, A.check_label, A.site_name,
    )
    with connect(DB_PATH) as conn:
        rr = _load_recurring(conn, rid)
        baseline_block = _baseline_loaded_block(conn, rr)
        gsc_section = _gsc_section(conn, rr)
        ga4_section = _ga4_section(conn, rr)
        blog_section = _blog_section(conn, rr)
        combined_opps = _count_opportunities(conn, rid)
    s = rr["summary"]

    def card(label: str, value: Any, cls: str = "") -> str:
        return f"<div class='card'><strong>{escape(label)}</strong><span class='kpi {cls}'>{safe(value)}</span></div>"

    # 1. Executive summary
    exec_summary = f"""
    <div class='section'>
      <div class='section-header'><h3>Executive Summary</h3>
        <span class='pill'>Baseline Run {safe(rr.get('baseline_run_id'))} → Latest Run {safe(rr.get('compare_run_id'))}</span></div>
      <div class='cards'>
        {card('Fixed', s.get('fixed_count') or 0)}
        {card('Improved', s.get('improved_count') or 0)}
        {card('Still open', (s.get('still_open_count') or 0) + (s.get('declined_count') or 0))}
        {card('Not rechecked', s.get('not_rechecked_count') or 0)}
        {card('Opportunities found', combined_opps['total'])}
      </div>
      <p class='muted small'>Opportunities found = {combined_opps['gsc']} Search Console + {combined_opps['ga4']} GA4 weak page(s) + {combined_opps['blog']} blog idea(s).</p>
      <p>{safe(s.get('executive_summary'))}</p>
    </div>
    """

    # 2/3. Issue recheck table (Part 5)
    def recheck_row(r: dict[str, Any]) -> str:
        result = str(r.get("result") or "")
        page = r.get("page_url")
        page_cell = (
            f"<a href='{escape(str(page))}' target='_blank' rel='noopener'>{safe((urlparse(str(page)).path or '/')[:60])}</a>"
            if page else "—"
        )
        return (
            f"<tr class='frow' data-f='{_result_tag(result)}'>"
            f"<td>{check_label(r.get('check_type'))}</td>"
            f"<td>{page_cell}</td>"
            f"<td>{safe(r.get('previous_status'))}</td>"
            f"<td>{safe(r.get('current_status'))}</td>"
            f"<td><span class='pill {_result_pill(result)}'>{safe(result)}</span></td>"
            f"<td>{safe(r.get('what_found'))}</td>"
            f"<td>{safe(r.get('recommendation'))}</td>"
            f"<td>{safe(r.get('priority'))}</td>"
            f"<td>{safe(r.get('done'))}</td>"
            f"<td>{safe(r.get('next_action'))}</td></tr>"
        )

    # Collapsed by default: show only summary + first 20 rows; full list is paginated
    # server-side at /recurring-runs/{rid}/rechecks so 1000+ rows never render here.
    total_issues = s.get("total_issues") or len(rr["rechecks"])
    if rr["rechecks"]:
        first20 = "".join(recheck_row(r) for r in rr["rechecks"][:20])
        recheck_filters = [
            ("all", "All"), ("fixed", "Fixed"), ("improved", "Improved"),
            ("stillopen", "Still Open"), ("declined", "Declined"), ("notrechecked", "Not Rechecked"),
        ]
        more = (f"Showing first 20 of {total_issues}. "
                f"<a href='/recurring-runs/{rid}/rechecks'>View all {total_issues} issues →</a>"
                if total_issues > 20 else f"Showing all {total_issues}.")
        recheck_section = f"""
        <div class='section'>
          <div class='section-header'><h3>Recheck Existing Issues</h3>
            <span style='display:flex;gap:8px;align-items:center;flex-wrap:wrap'><span class='pill'>{total_issues} issues</span>{_export_btn(rid, 'rechecks')}</span></div>
          <div class='cards'>
            {card('Fixed', s.get('fixed_count') or 0)}
            {card('Improved', s.get('improved_count') or 0)}
            {card('Still open', (s.get('still_open_count') or 0) + (s.get('declined_count') or 0))}
            {card('Not rechecked', s.get('not_rechecked_count') or 0)}
            {card('Total issues', total_issues)}
          </div>
          <details class='tree' style='margin-top:10px'>
            <summary>View details</summary>
            <p class='muted small' style='margin:8px 0'>{more}</p>
            {filter_bar('recheck', recheck_filters)}
            <div class='tablewrap'><table id='recheck'><tr><th>Issue</th><th>Page URL</th><th>Previous Status</th><th>Current Status</th>
              <th>Result</th><th>What We Found</th><th>Recommendation</th><th>Priority</th><th>Done?</th><th>Next Action</th></tr>
              {first20}</table></div>
          </details>
        </div>
        """
    else:
        recheck_section = (
            "<div class='section'><div class='section-header'><h3>Recheck Existing Issues</h3></div>"
            "<p class='empty-note'>No open issues were recorded in the baseline audit — nothing to recheck.</p></div>"
        )

    # Trends stays a later-phase placeholder (Phase 5 excludes it by product decision).
    trends_section = """
    <div class='section'>
      <div class='section-header'><h3>Google Trends</h3><span class='pill NotAvailable'>Later phase</span></div>
      <p class='muted'>Google Trends is not part of this phase. Blog Opportunities are generated from Search Console,
        GA4 and on-page audit evidence without Trends.</p>
    </div>
    """
    # GA4 Behavior (Phase 3) + Blog Opportunities (Phase 5) render from stored rows
    # (built above inside the DB block as ga4_section / blog_section).

    # 9. Recurring task list (inline preview + link)
    task_rows = "".join(
        f"<tr class='frow' data-f='{escape(str(t.get('status') or 'Open').lower())}'>"
        f"<td>{safe(t.get('task'))}</td><td>{safe(t.get('category'))}</td>"
        f"<td>{safe((urlparse(str(t.get('page_url') or '')).path or '') or '—')}</td>"
        f"<td>{safe(t.get('priority'))}</td><td>{safe(t.get('recommendation'))}</td>"
        f"<td>{safe(t.get('status'))}</td><td>{safe(t.get('recheck_needed'))}</td></tr>"
        for t in rr["tasks"]
    )
    tasks_section = f"""
    <div class='section'>
      <div class='section-header'><h3>Recurring Task List</h3>
        <span style='display:flex;gap:8px;align-items:center;flex-wrap:wrap'>{_export_btn(rid, 'tasks')}<a class='btn small secondary' href='/recurring-runs/{rid}/tasks'>Open full task board</a></span></div>
      <div class='tablewrap'><table><tr><th>Task</th><th>Category</th><th>Page</th><th>Priority</th><th>Recommendation</th><th>Status</th><th>Recheck?</th></tr>
        {task_rows or "<tr><td colspan='7' class='muted'>No recurring tasks — everything is fixed or there were no issues.</td></tr>"}</table></div>
    </div>
    """

    # 10. Next actions — when there is no newer On-Page audit, show ONE clean message + CTA
    #     (not a repeated "run a new audit" bullet per issue). Otherwise dedupe bullets.
    no_newer_audit = (not rr.get("compare_run_id")) or (rr.get("baseline_run_id") == rr.get("compare_run_id"))
    if no_newer_audit:
        next_section = f"""
        <div class='section'>
          <div class='section-header'><h3>Next Actions</h3></div>
          <p>No newer On-Page audit found yet. Run a new On-Page audit first, then re-run this recurring check to
            compare Fixed / Still Open results.</p>
          <a class='btn' href='/audits/new?project_id={rr.get('pid')}'>Run new On-Page audit</a>
        </div>
        """
    else:
        seen: set[str] = set()
        next_items: list[str] = []
        for r in rr["rechecks"]:
            if str(r.get("result")) == "Fixed":
                continue
            na = str(r.get("next_action") or "").strip()
            key = na.lower()
            if not na or key in seen:
                continue
            seen.add(key)
            next_items.append(f"<li>{safe(na)} <span class='muted small'>({check_label(r.get('check_type'))})</span></li>")
            if len(next_items) >= 12:
                break
        next_section = (
            "<div class='section'><div class='section-header'><h3>Next Actions</h3></div><ul>"
            + ("".join(next_items) or "<li class='muted'>No follow-up actions — all rechecked issues are fixed.</li>")
            + "</ul></div>"
        )

    # SaaS-style tabbed layout: each section is its own tab so GSC/GA4/Trends/Blog are
    # always one click away, never behind 1000+ recheck rows. JS/CSS are scoped to this
    # report body so other pages are unaffected.
    tabs = [
        ("overview", "Overview", exec_summary + baseline_block + next_section),
        ("recheck", "Recheck Existing Issues", recheck_section),
        ("gsc", "Search Console", gsc_section),
        ("ga4", "GA4 Behavior", ga4_section),
        ("trends", "Trends", trends_section),
        ("blog", "Blog Opportunities", blog_section),
        ("tasks", "Tasks", tasks_section),
    ]
    nav_btns = "".join(
        "<button class='tabbtn{a}' data-tabbtn='{k}' onclick=\"showReportTab('{k}')\">{lbl}</button>".format(
            a=(" active" if i == 0 else ""), k=k, lbl=escape(lbl))
        for i, (k, lbl, _) in enumerate(tabs)
    )
    panels = "".join(
        "<div data-tabpanel='{k}'{style}>{content}</div>".format(
            k=k, style=("" if i == 0 else " style='display:none'"), content=content)
        for i, (k, _lbl, content) in enumerate(tabs)
    )
    tab_css = """
    <style>
    .tabnav{position:sticky;top:0;z-index:5;background:#eef1f6;display:flex;flex-wrap:wrap;gap:6px;padding:10px 0;margin:0 0 16px;border-bottom:1px solid #d9deea;box-shadow:0 3px 8px rgba(16,24,40,.05)}
    .tabbtn{padding:8px 15px;border:1px solid #d4d9e2;background:#fff;border-radius:999px;cursor:pointer;font-size:13px;font-weight:600;color:#3a4253;transition:all .12s ease}
    .tabbtn:hover{background:#f3f5f9;border-color:#c3cad6}
    .tabbtn.active{background:#0b57d0;color:#fff;border-color:#0b57d0;box-shadow:0 2px 6px rgba(11,87,208,.25)}
    </style>
    """
    tab_js = """
    <script>
    (function(){
      function show(name){
        var ps=document.querySelectorAll('[data-tabpanel]');
        for(var i=0;i<ps.length;i++){ps[i].style.display=(ps[i].getAttribute('data-tabpanel')===name)?'':'none';}
        var bs=document.querySelectorAll('[data-tabbtn]');
        for(var j=0;j<bs.length;j++){bs[j].className='tabbtn'+(bs[j].getAttribute('data-tabbtn')===name?' active':'');}
        if(history.replaceState){history.replaceState(null,'','#tab-'+name);}
      }
      window.showReportTab=show;
      window.toggleMore=function(btn,tableId){
        var t=document.getElementById(tableId); if(!t) return;
        var rows=t.querySelectorAll('tr.morerow'); if(!rows.length) return;
        var hidden=rows[0].style.display==='none';
        for(var i=0;i<rows.length;i++){rows[i].style.display=hidden?'':'none';}
        if(!btn.getAttribute('data-label')) btn.setAttribute('data-label', btn.textContent);
        btn.textContent=hidden?'Collapse':btn.getAttribute('data-label');
      };
      window.blogFilter=function(btn,val){
        var cards=document.querySelectorAll('.bcard');
        for(var i=0;i<cards.length;i++){
          var f=' '+(cards[i].getAttribute('data-f')||'')+' ';
          cards[i].style.display=(val==='all'||f.indexOf(' '+val+' ')>=0)?'':'none';
        }
        var bar=document.getElementById('blogfbar');
        if(bar){var bs=bar.querySelectorAll('button');for(var j=0;j<bs.length;j++){bs[j].className=(bs[j].getAttribute('data-v')===val)?'active':'';}}
      };
      document.addEventListener('DOMContentLoaded',function(){
        var h=(location.hash||'').replace('#tab-','');
        var names=[];var ps=document.querySelectorAll('[data-tabpanel]');
        for(var i=0;i<ps.length;i++){names.push(ps[i].getAttribute('data-tabpanel'));}
        show(names.indexOf(h)>=0?h:(names[0]||'overview'));
      });
    })();
    </script>
    """
    _pid = rr.get("pid")
    _dr = _date_range_of(rr)
    _dr_notice = (f"<p class='muted small' style='color:#95630a;margin:4px 0 0'>{safe(_dr['notice'])}</p>"
                  if _dr.get("notice") else "")
    _gsc_src = (f"<span class='pill {'Healthy' if rr.get('gsc_property') else 'NotAvailable'}'>"
                f"Search Console: {'connected' if rr.get('gsc_property') else 'not connected'}</span>")
    _ga4_src = (f"<span class='pill {'Healthy' if rr.get('ga4_property') else 'NotAvailable'}'>"
                f"GA4: {'connected' if rr.get('ga4_property') else 'not connected'}</span>")
    body = f"""
    <div class='report-head'>
      <h1 class='report-title'>Final Recurring SEO Report · {safe(site_name(rr['domain']))}</h1>
      <div class='report-meta'>
        <a href='/projects/{_pid}'>← {safe(site_name(rr['domain']))}</a>
        <span>{safe(rr.get('created_at'))}</span>
        <span class='pill'>Run: {safe(rr.get('run_type'))}</span>
        <span class='pill'>Window: {safe(_dr['label'])}</span>
        {_gsc_src} {_ga4_src}
      </div>
      {_dr_notice}
      <div class='report-actions'>
        <a class='btn secondary' href='/recurring-runs/{rid}/export/summary.csv'>⬇ Export full report (CSV)</a>
        <a class='btn secondary' href='/projects/{_pid}/recurring/new'>↻ Run new recurring report</a>
        <a class='btn secondary' href='/audits/new?project_id={_pid}'>Run new On-Page audit</a>
      </div>
    </div>
    {tab_css}
    <div class='tabnav'>{nav_btns}</div>
    {panels}
    {tab_js}
    """
    return A.html_page(f"Recurring SEO Report · {site_name(rr['domain'])}", body)


@router.get("/recurring-runs/{rid}/rechecks", response_class=HTMLResponse)
def recurring_rechecks(rid: int, status: str = "", offset: int = 0):
    """Server-side paginated + filterable full recheck list (avoids rendering 1000+ rows
    inside the report)."""
    A = _ui()
    safe, check_label, site_name = A.safe, A.check_label, A.site_name
    page_size = 50
    offset = max(0, int(offset))
    status_map = {"fixed": "Fixed", "improved": "Improved", "stillopen": "Still Open",
                  "declined": "Declined", "notrechecked": "Not Rechecked"}
    result_filter = status_map.get(status.lower()) if status else None

    with connect(DB_PATH) as conn:
        rr = row_to_dict(conn.execute(
            "SELECT rr.id, rr.project_id AS pid, p.domain FROM recurring_runs rr "
            "JOIN projects p ON p.id = rr.project_id WHERE rr.id = ?", (rid,),
        ).fetchone())
        if not rr:
            raise HTTPException(status_code=404, detail="Recurring run not found")
        where = "recurring_run_id = ?"
        params: list[Any] = [rid]
        if result_filter:
            where += " AND result = ?"
            params.append(result_filter)
        total = (row_to_dict(conn.execute(
            f"SELECT COUNT(*) AS c FROM recurring_issue_rechecks WHERE {where}", params
        ).fetchone()) or {}).get("c") or 0
        rows = rows_to_dicts(conn.execute(
            f"SELECT * FROM recurring_issue_rechecks WHERE {where} ORDER BY id LIMIT ? OFFSET ?",
            params + [page_size, offset],
        ).fetchall())

    def row_html(r: dict[str, Any]) -> str:
        page = r.get("page_url")
        page_cell = (f"<a href='{escape(str(page))}' target='_blank' rel='noopener'>{safe((urlparse(str(page)).path or '/')[:60])}</a>"
                     if page else "—")
        return (f"<tr><td>{check_label(r.get('check_type'))}</td><td>{page_cell}</td>"
                f"<td>{safe(r.get('previous_status'))}</td><td>{safe(r.get('current_status'))}</td>"
                f"<td><span class='pill {_result_pill(str(r.get('result') or ''))}'>{safe(r.get('result'))}</span></td>"
                f"<td>{safe(r.get('what_found'))}</td><td>{safe(r.get('recommendation'))}</td>"
                f"<td>{safe(r.get('priority'))}</td><td>{safe(r.get('done'))}</td><td>{safe(r.get('next_action'))}</td></tr>")

    body_rows = "".join(row_html(r) for r in rows) or "<tr><td colspan='10' class='muted'>No issues match this filter.</td></tr>"

    def flink(token: str, label: str) -> str:
        active = "background:#0b57d0;color:#fff;border-color:#0b57d0;" if (status.lower() == token or (token == "" and not status)) else ""
        return f"<a class='btn small secondary' style='{active}' href='/recurring-runs/{rid}/rechecks?status={token}'>{escape(label)}</a>"

    filt = " ".join(flink(t, l) for t, l in [("", "All"), ("fixed", "Fixed"), ("improved", "Improved"),
                                             ("stillopen", "Still Open"), ("declined", "Declined"), ("notrechecked", "Not Rechecked")])
    start = offset + 1 if rows else 0
    end = offset + len(rows)
    prev_link = (f"<a class='btn small secondary' href='/recurring-runs/{rid}/rechecks?status={status}&offset={max(0, offset - page_size)}'>← Prev</a>"
                 if offset > 0 else "")
    next_link = (f"<a class='btn small secondary' href='/recurring-runs/{rid}/rechecks?status={status}&offset={offset + page_size}'>Next →</a>"
                 if end < total else "")
    body = f"""
    <div class='page-head'><h1>Recheck Existing Issues</h1>
      <a class='btn secondary' href='/recurring-runs/{rid}'>← Back to report</a></div>
    <p class='muted'>{safe(site_name(rr['domain']))} · {total} issues{(' · ' + escape(result_filter)) if result_filter else ''}</p>
    <div class='fbar'>{filt}</div>
    <div class='tablewrap'><table><tr><th>Issue</th><th>Page URL</th><th>Previous Status</th><th>Current Status</th><th>Result</th>
      <th>What We Found</th><th>Recommendation</th><th>Priority</th><th>Done?</th><th>Next Action</th></tr>{body_rows}</table></div>
    <p class='muted small' style='margin-top:10px'>Showing {start}–{end} of {total}. {prev_link} {next_link}</p>
    """
    return A.html_page(f"Rechecks · {site_name(rr['domain'])}", body)


# --------------------------------------------------------------------------- #
# CSV export (Phase 6.2) — STORED rows only; no recompute, no GSC/GA4 API calls
# --------------------------------------------------------------------------- #
def _domain_slug(domain: Any) -> str:
    host = re.sub(r"^www\.", "", _ui().site_name(domain))
    parts = host.split(".")
    if len(parts) > 1:
        parts = parts[:-1]  # drop the TLD for a cleaner filename
    return re.sub(r"[^a-z0-9]+", "-", "-".join(parts).lower()).strip("-") or "site"


def _csv_pct(v: Any) -> str:
    try:
        return f"{float(v) * 100:.1f}%"
    except (TypeError, ValueError):
        return ""


def _csv_pos(v: Any) -> str:
    try:
        return f"{float(v):.1f}"
    except (TypeError, ValueError):
        return ""


def _csv_secs(v: Any) -> str:
    try:
        return f"{float(v):.0f}s"
    except (TypeError, ValueError):
        return ""


def _export_btn(rid: int, section: str, label: str = "Export CSV") -> str:
    return f"<a class='btn small secondary' href='/recurring-runs/{rid}/export/{section}.csv'>{escape(label)}</a>"


def _rows_for(conn, rid: int, table: str, where: str = "", order: str = "id") -> list[dict[str, Any]]:
    # table/where/order are hardcoded literals from the builders below (no user input).
    try:
        sql = f"SELECT * FROM {table} WHERE recurring_run_id = ?{(' AND ' + where) if where else ''} ORDER BY {order}"
        return rows_to_dicts(conn.execute(sql, (rid,)).fetchall())
    except Exception:
        return []


def _build_summary_csv(conn, rr):
    A = _ui()
    rid = int(rr["id"])
    s = row_to_dict(conn.execute("SELECT * FROM recurring_report_summary WHERE recurring_run_id = ?", (rid,)).fetchone()) or {}
    opp = _count_opportunities(conn, rid)
    dr = _date_range_of(rr)
    header = ["Metric", "Value"]
    rows = [
        ("Website", A.site_name(rr.get("domain"))),
        ("Report date", rr.get("created_at")),
        ("Date range", dr["label"]),
        ("Run type", rr.get("run_type")),
        ("Baseline run", rr.get("baseline_run_id")),
        ("Compare/latest run", rr.get("compare_run_id")),
        ("Total issues", s.get("total_issues") or 0),
        ("Fixed", s.get("fixed_count") or 0),
        ("Improved", s.get("improved_count") or 0),
        ("Still open", (s.get("still_open_count") or 0) + (s.get("declined_count") or 0)),
        ("Not rechecked", s.get("not_rechecked_count") or 0),
        ("GSC opportunities", opp["gsc"]),
        ("GA4 weak pages", opp["ga4"]),
        ("Blog opportunities", opp["blog"]),
        ("Executive summary", s.get("executive_summary") or ""),
    ]
    return header, rows


def _build_rechecks_csv(conn, rr):
    A = _ui()
    rows_db = _rows_for(conn, int(rr["id"]), "recurring_issue_rechecks")
    header = ["Issue", "Page URL", "Previous Status", "Current Status", "Result",
              "What We Found", "Recommendation", "Priority", "Done", "Next Action"]
    rows = [(A.check_label(r.get("check_type")), r.get("page_url"), r.get("previous_status"),
             r.get("current_status"), r.get("result"), r.get("what_found"), r.get("recommendation"),
             r.get("priority"), r.get("done"), r.get("next_action")) for r in rows_db]
    return header, rows


def _build_gsc_opps_csv(conn, rr):
    rows_db = _rows_for(conn, int(rr["id"]), "gsc_query_checks",
                        where="opportunity_type IS NOT NULL AND opportunity_type <> ''", order="impressions DESC, id")
    header = ["Page URL", "Query", "Clicks", "Impressions", "CTR", "Average Position",
              "Opportunity Type", "What We Found", "Recommendation"]
    rows = [(r.get("page_url"), r.get("query"), int(r.get("clicks") or 0), int(r.get("impressions") or 0),
             _csv_pct(r.get("ctr")), _csv_pos(r.get("avg_position")), r.get("opportunity_type"),
             r.get("what_found"), r.get("recommendation")) for r in rows_db]
    return header, rows


def _build_gsc_early_csv(conn, rr):
    rows_db = _rows_for(conn, int(rr["id"]), "gsc_query_checks",
                        where="(opportunity_type IS NULL OR opportunity_type = '')", order="impressions DESC, id")
    header = ["Page URL", "Query", "Clicks", "Impressions", "CTR", "Average Position"]
    rows = [(r.get("page_url"), r.get("query"), int(r.get("clicks") or 0), int(r.get("impressions") or 0),
             _csv_pct(r.get("ctr")), _csv_pos(r.get("avg_position"))) for r in rows_db]
    return header, rows


def _build_ga4_weak_csv(conn, rr):
    rows_db = _rows_for(conn, int(rr["id"]), "ga4_behavior_checks",
                        where="weak_page_reason IS NOT NULL AND weak_page_reason <> ''", order="sessions DESC, id")
    header = ["Page", "Sessions", "Users", "Views", "Engagement Rate", "Bounce Rate",
              "Avg Engagement Time/Session", "Weak Page Reason", "What We Found", "Recommendation"]
    rows = [(r.get("page_url"), int(r.get("sessions") or 0), int(r.get("users") or 0), int(r.get("views") or 0),
             _csv_pct(r.get("engagement_rate")), _csv_pct(r.get("bounce_rate")), _csv_secs(r.get("avg_engagement_time")),
             r.get("weak_page_reason"), r.get("what_found"), r.get("recommendation")) for r in rows_db]
    return header, rows


def _build_ga4_other_csv(conn, rr):
    rows_db = _rows_for(conn, int(rr["id"]), "ga4_behavior_checks",
                        where="(weak_page_reason IS NULL OR weak_page_reason = '')", order="sessions DESC, id")
    header = ["Page", "Sessions", "Users", "Views", "Engagement Rate", "Bounce Rate", "Avg Engagement Time/Session"]
    rows = [(r.get("page_url"), int(r.get("sessions") or 0), int(r.get("users") or 0), int(r.get("views") or 0),
             _csv_pct(r.get("engagement_rate")), _csv_pct(r.get("bounce_rate")), _csv_secs(r.get("avg_engagement_time"))) for r in rows_db]
    return header, rows


def _build_blog_csv(conn, rr):
    rows_db = _rows_for(conn, int(rr["id"]), "blog_opportunities",
                        order="CASE priority WHEN 'High' THEN 1 WHEN 'Medium' THEN 2 ELSE 3 END, id")
    header = ["Blog Topic", "Target Keyword", "Source", "Priority", "Supporting Evidence",
              "Existing Page", "Proposed URL", "Internal Links", "Suggested Anchor",
              "Content Brief", "Why This Helps SEO", "Next Action"]
    rows = [(r.get("blog_topic"), r.get("target_keyword"), r.get("source_of_opportunity"), r.get("priority"),
             r.get("search_demand_evidence"), r.get("target_page"), r.get("suggested_url"),
             r.get("internal_links_to_add"), r.get("suggested_anchor_text"), r.get("suggested_outline"),
             r.get("recommendation"), r.get("next_action")) for r in rows_db]
    return header, rows


def _build_tasks_csv(conn, rr):
    rows_db = _rows_for(conn, int(rr["id"]), "recurring_tasks")
    header = ["Task", "Category", "Page URL", "Priority", "What We Found", "Recommendation",
              "Owner", "Status", "Due Date", "Recheck Needed"]
    rows = [(r.get("task"), r.get("category"), r.get("page_url"), r.get("priority"), r.get("what_found"),
             r.get("recommendation"), r.get("owner"), r.get("status"), r.get("due_date"), r.get("recheck_needed")) for r in rows_db]
    return header, rows


_EXPORT_SECTIONS = {
    "summary": _build_summary_csv,
    "rechecks": _build_rechecks_csv,
    "gsc-opportunities": _build_gsc_opps_csv,
    "gsc-early": _build_gsc_early_csv,
    "ga4-weak": _build_ga4_weak_csv,
    "ga4-other": _build_ga4_other_csv,
    "blog": _build_blog_csv,
    "tasks": _build_tasks_csv,
}


@router.get("/recurring-runs/{rid}/export/{section}.csv")
def recurring_export(rid: int, section: str):
    """Stream a CSV of STORED rows for one report section. No recompute, no API calls.
    Empty sections return a valid CSV with headers and no data rows."""
    builder = _EXPORT_SECTIONS.get(section)
    if builder is None:
        raise HTTPException(status_code=404, detail="Unknown export section")
    with connect(DB_PATH) as conn:
        rr = row_to_dict(conn.execute(
            "SELECT rr.*, p.domain, p.id AS pid FROM recurring_runs rr "
            "JOIN projects p ON p.id = rr.project_id WHERE rr.id = ?", (rid,)).fetchone())
        if not rr:
            raise HTTPException(status_code=404, detail="Recurring run not found")
        header, rows = builder(conn, rr)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    for row in rows:
        writer.writerow(["" if v is None else v for v in row])
    date = (str(rr.get("created_at") or "")[:10]) or _dt.date.today().isoformat()
    filename = f"{_domain_slug(rr.get('domain'))}_{section}_{date}.csv"
    return Response(
        buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/recurring-runs/{rid}/tasks", response_class=HTMLResponse)
def recurring_tasks_board(rid: int):
    A = _ui()
    safe, filter_bar = A.safe, A.filter_bar
    with connect(DB_PATH) as conn:
        rr = _load_recurring(conn, rid)
    rows = "".join(
        f"<tr class='frow' data-f='{escape(str(t.get('status') or 'Open').lower())} {escape(str(t.get('priority') or '').lower())}'>"
        f"<td>{safe(t.get('task'))}</td><td>{safe(t.get('category'))}</td>"
        f"<td>{safe(t.get('page_url'))}</td><td>{safe(t.get('priority'))}</td>"
        f"<td>{safe(t.get('what_found'))}</td><td>{safe(t.get('recommendation'))}</td>"
        f"<td>{safe(t.get('owner'))}</td><td>{safe(t.get('status'))}</td>"
        f"<td>{safe(t.get('due_date'))}</td><td>{safe(t.get('recheck_needed'))}</td></tr>"
        for t in rr["tasks"]
    )
    filters = [("all", "All"), ("open", "Open"), ("in progress", "In Progress"), ("done", "Done"), ("skipped", "Skipped")]
    body = f"""
    <div class='page-head'><h1>Recurring Task List</h1>
      <a class='btn secondary' href='/recurring-runs/{rid}'>← Back to report</a></div>
    <p class='muted'>{A.site_name(rr['domain'])} · recurring run {rid}</p>
    {filter_bar('rtasks', filters)}
    <div class='tablewrap'><table id='rtasks'><tr><th>Task</th><th>Category</th><th>Page URL</th><th>Priority</th>
      <th>What We Found</th><th>Recommendation</th><th>Owner</th><th>Status</th><th>Due</th><th>Recheck?</th></tr>
      {rows or "<tr><td colspan='10' class='muted'>No recurring tasks.</td></tr>"}</table></div>
    """
    return A.html_page(f"Recurring Tasks · {A.site_name(rr['domain'])}", body)


# --------------------------------------------------------------------------- #
# Embeddable block for the project page (called by app.project_detail)
# --------------------------------------------------------------------------- #
def project_recurring_block(conn, project_id: int) -> str:
    """Latest recurring report card + collapsed history, shown on the project page.
    Defensive: returns a minimal block if the recurring tables don't exist yet."""
    A = _ui()
    safe = A.safe
    try:
        runs = rows_to_dicts(conn.execute(
            "SELECT * FROM recurring_runs WHERE project_id = ? ORDER BY id DESC", (project_id,)
        ).fetchall())
    except Exception:
        runs = []
    new_btn = f"<a class='btn secondary' href='/projects/{project_id}/recurring/new'>Run Recurring SEO Check</a>"
    if not runs:
        return (
            "<div class='section'><div class='section-header'><h3>Off-Page / Recurring SEO</h3></div>"
            f"<p class='empty-note'>No recurring checks yet. {new_btn}</p></div>"
        )
    latest = runs[0]
    summ = row_to_dict(conn.execute(
        "SELECT * FROM recurring_report_summary WHERE recurring_run_id = ?", (int(latest["id"]),)
    ).fetchone()) or {}
    history = "".join(
        f"<tr class='frow'><td><a href='/recurring-runs/{int(r['id'])}'>Recurring {int(r['id'])}</a></td>"
        f"<td>{safe(r.get('created_at'))}</td><td>{safe(r.get('run_type'))}</td>"
        f"<td>{safe(r.get('schedule_frequency'))}</td></tr>"
        for r in runs
    )
    return f"""
    <div class='section'>
      <div class='section-header'><h3>Off-Page / Recurring SEO</h3>{new_btn}</div>
      <div class='cards'>
        <div class='card'><strong>Latest recurring report</strong><span class='kpi' style='font-size:16px'>{safe(latest.get('created_at'))}</span></div>
        <div class='card'><strong>Fixed</strong><span class='kpi'>{safe(summ.get('fixed_count') or 0)}</span></div>
        <div class='card'><strong>Still open</strong><span class='kpi'>{safe((summ.get('still_open_count') or 0) + (summ.get('declined_count') or 0))}</span></div>
        <div class='card'><strong>Not rechecked</strong><span class='kpi'>{safe(summ.get('not_rechecked_count') or 0)}</span></div>
      </div>
      <p><a class='btn' href='/recurring-runs/{int(latest['id'])}'>Open latest recurring report</a></p>
      <details class='tree'><summary>Recurring run history ({len(runs)})</summary>
        <div class='tablewrap'><table><tr><th>Run</th><th>Date</th><th>Type</th><th>Schedule</th></tr>{history}</table></div>
      </details>
    </div>
    """
