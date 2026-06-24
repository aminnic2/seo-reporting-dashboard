"""Website-level integrations / connections (Phase 4).

Each website (project) connects Search Console and GA4 **once**; recurring checks then
reuse the saved property automatically. Credentials stay in the server env (the existing
service-account model) — this module stores ONLY per-website property ids / settings /
status / last-test results in the ``project_integrations`` table.

A FastAPI router (mounted by app.py) provides the Connections UI + Connect/Test/Edit/
Disconnect actions. "Test" reuses the existing GSC/GA4 adapters as-is (a tiny row_limit=1
fetch) — it does not modify any API logic. ``project_connections_block`` renders the
connection cards on the project page; ``summary_for_form`` renders the compact
"Connections used for this run" panel on the recurring form.
"""
from __future__ import annotations

import json
import os
import time
from html import escape
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .db import DEFAULT_DB_PATH, connect, row_to_dict, rows_to_dicts
from .integrations import ga4_service, search_console_service

DB_PATH = Path(os.environ.get("SEO_DASHBOARD_DB", str(DEFAULT_DB_PATH)))
router = APIRouter(tags=["connections"])

TYPES = ("gsc", "ga4", "trends", "blog")
TYPE_LABELS = {
    "gsc": "Google Search Console",
    "ga4": "Google Analytics 4",
    "trends": "Google Trends",
    "blog": "Blog / RSS / Content Sources",
}


def _ui():
    from . import app

    return app


# --------------------------------------------------------------------------- #
# Storage helpers (one row per project + integration_type)
# --------------------------------------------------------------------------- #
def get_integration(conn, project_id: int, itype: str) -> dict[str, Any] | None:
    try:
        return row_to_dict(conn.execute(
            "SELECT * FROM project_integrations WHERE project_id = ? AND integration_type = ?",
            (project_id, itype),
        ).fetchone())
    except Exception:
        return None  # table may not exist on a very old DB (created on next startup)


def get_all_integrations(conn, project_id: int) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    try:
        for r in rows_to_dicts(conn.execute(
            "SELECT * FROM project_integrations WHERE project_id = ?", (project_id,)
        ).fetchall()):
            out[str(r.get("integration_type"))] = r
    except Exception:
        pass
    return out


def set_integration(conn, project_id: int, itype: str, *, status: str | None, property_value: str | None,
                    settings_json: str | None, last_tested_at: str | None = None,
                    last_test_status: str | None = None, last_test_message: str | None = None) -> None:
    """Full upsert of a connection row (create or replace all mutable fields)."""
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    if get_integration(conn, project_id, itype):
        conn.execute(
            """UPDATE project_integrations
               SET status=?, property_value=?, settings_json=?, last_tested_at=?,
                   last_test_status=?, last_test_message=?, updated_at=?
               WHERE project_id=? AND integration_type=?""",
            (status, property_value, settings_json, last_tested_at, last_test_status,
             last_test_message, now, project_id, itype),
        )
    else:
        conn.execute(
            """INSERT INTO project_integrations
               (project_id, integration_type, status, property_value, settings_json,
                last_tested_at, last_test_status, last_test_message, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (project_id, itype, status, property_value, settings_json,
             last_tested_at, last_test_status, last_test_message, now),
        )


# --------------------------------------------------------------------------- #
# Test logic — reuses existing adapters (no API-logic changes)
# --------------------------------------------------------------------------- #
def _map_test_result(res: dict[str, Any]) -> tuple[str, str]:
    if res.get("configured"):
        n = len(res.get("rows") or [])
        base = res.get("message") or "Connected."
        return ("connected", base if n else f"{base} (no rows in the last 28 days, but the property is accessible.)")
    msg = res.get("message") or "Unknown error."
    low = msg.lower()
    if any(k in low for k in ("denied", "permission", "does not have", "viewer", "access")):
        return ("needs_access", msg)
    if any(k in low for k in ("not configured", "credentials", "not set", "not installed", "no ga4 property", "no search console property")):
        return ("not_configured", msg)
    return ("error", msg)


def test_gsc(property_value: str) -> tuple[str, str]:
    try:
        res = search_console_service.fetch_query_report(property_value, row_limit=1)
    except Exception as e:  # adapter already guards; belt-and-suspenders
        return ("error", f"Test failed: {e}")
    return _map_test_result(res)


def test_ga4(property_value: str) -> tuple[str, str]:
    try:
        res = ga4_service.fetch_behavior_report(property_value, row_limit=1)
    except Exception as e:
        return ("error", f"Test failed: {e}")
    return _map_test_result(res)


def _split_list(value: str) -> list[str]:
    return [p.strip() for p in str(value or "").replace("\n", ",").split(",") if p.strip()]


# --------------------------------------------------------------------------- #
# Rendering — status, cards, summary
# --------------------------------------------------------------------------- #
_STATUS = {
    "connected": ("Connected", "Healthy"),
    "enabled": ("Enabled", "Healthy"),
    "needs_access": ("Needs access", "NeedsWork"),
    "error": ("Error", "Critical"),
    "not_configured": ("Not configured", "NotAvailable"),
    "coming_later": ("Coming later", "NotAvailable"),
}


def _status_for(itype: str, integ: dict[str, Any] | None) -> str:
    if itype == "blog":
        return "coming_later"
    return (integ or {}).get("status") or "not_configured"


def _btns(project_id: int, itype: str, integ: dict[str, Any] | None) -> str:
    if itype == "blog":
        return "<button class='btn small secondary' disabled style='opacity:.5'>Coming later</button>"
    integ = integ or {}
    edit = f"/projects/{project_id}/connections/{itype}/edit"
    test = f"/projects/{project_id}/connections/{itype}/test"
    disc = f"/projects/{project_id}/connections/{itype}/disconnect"
    configured = _status_for(itype, integ) in ("connected", "needs_access", "error", "enabled")
    parts = [f"<a class='btn small' href='{edit}'>{'Edit' if configured else 'Connect'}</a>"]
    if itype in ("gsc", "ga4") and integ.get("property_value"):
        parts.append(
            f"<form method='post' action='{test}' style='display:inline'>"
            "<button class='btn small secondary'>Test connection</button></form>"
        )
    if configured:
        verb = "Disable" if itype == "trends" else "Disconnect"
        parts.append(
            f"<form method='post' action='{disc}' style='display:inline' "
            f"onsubmit=\"return confirm('{verb} this connection?')\">"
            f"<button class='btn small secondary' style='border-color:#b3261e;color:#b3261e'>{verb}</button></form>"
        )
    return " ".join(parts)


def _card(project_id: int, itype: str, integ: dict[str, Any] | None) -> str:
    A = _ui()
    safe = A.safe
    integ = integ or {}
    status = _status_for(itype, integ)
    label, pill = _STATUS.get(status, _STATUS["not_configured"])

    if itype in ("gsc", "ga4"):
        detail = f"Property: <strong>{safe(integ.get('property_value') or 'Not set')}</strong>"
    elif itype == "trends":
        try:
            s = json.loads(integ.get("settings_json") or "{}")
        except Exception:
            s = {}
        detail = (f"Market: <strong>{safe(s.get('market') or 'Not set')}</strong> · "
                  f"Language: <strong>{safe(s.get('language') or 'Not set')}</strong> · "
                  f"Seeds: <strong>{len(s.get('seed_keywords') or [])}</strong>")
    else:
        detail = "RSS / content sources — prepares Blog Opportunities for a later phase."

    tested = ""
    if itype in ("gsc", "ga4") and integ.get("last_tested_at"):
        tested = (f"<p class='muted small' style='margin:4px 0 0'>Last tested: {safe(integ.get('last_tested_at'))}"
                  f" — {safe(integ.get('last_test_message'))}</p>")

    return f"""
    <div class='card' style='min-height:auto'>
      <div style='display:flex;justify-content:space-between;align-items:center;gap:8px'>
        <strong style='font-size:15px'>{escape(TYPE_LABELS[itype])}</strong>
        <span class='pill {pill}'>{escape(label)}</span></div>
      <p class='small' style='margin:8px 0 2px'>{detail}</p>
      {tested}
      <div style='margin-top:10px'>{_btns(project_id, itype, integ)}</div>
    </div>
    """


def _cards_html(project_id: int, integrations: dict[str, dict[str, Any]]) -> str:
    cards = "".join(_card(project_id, t, integrations.get(t)) for t in TYPES)
    return f"<div style='display:grid;grid-template-columns:1fr 1fr;gap:14px'>{cards}</div>"


def project_connections_block(conn, project_id: int) -> str:
    """Compact Connections section for the project page."""
    integrations = get_all_integrations(conn, project_id)
    return f"""
    <div class='section'>
      <div class='section-header'><h3>Connections</h3>
        <a class='btn small secondary' href='/projects/{project_id}/connections'>Manage connections</a></div>
      <p class='muted small'>Connect Search Console &amp; GA4 once per website — recurring checks reuse them automatically.
        Credentials stay on the server; only property ids/settings are saved here.</p>
      {_cards_html(project_id, integrations)}
    </div>
    """


def summary_for_form(integrations: dict[str, dict[str, Any]], project_id: int) -> str:
    """Read-only 'Connections used for this run' panel for the recurring form."""
    A = _ui()
    safe = A.safe

    def cfg_link(itype: str) -> str:
        return (f"<span class='muted'>Not configured</span> — "
                f"<a href='/projects/{project_id}/connections/{itype}/edit'>Configure in Connections</a>")

    gsc = integrations.get("gsc") or {}
    ga4 = integrations.get("ga4") or {}
    trends = integrations.get("trends") or {}

    gsc_line = (f"Connected to <strong>{safe(gsc.get('property_value'))}</strong>"
                if gsc.get("status") == "connected" and gsc.get("property_value") else cfg_link("gsc"))
    ga4_line = (f"Connected to <strong>{safe(ga4.get('property_value'))}</strong>"
                if ga4.get("status") == "connected" and ga4.get("property_value") else cfg_link("ga4"))
    trends_line = "Enabled" if trends.get("status") == "enabled" else cfg_link("trends")
    return f"""
    <div class='section' style='background:#f7f9fc'>
      <div class='section-header'><h3 style='font-size:15px'>Connections used for this run</h3>
        <a class='btn small secondary' href='/projects/{project_id}/connections'>Manage</a></div>
      <ul style='margin:6px 0 0;padding-left:18px;line-height:1.9'>
        <li>Search Console: {gsc_line}</li>
        <li>GA4: {ga4_line}</li>
        <li>Trends: {trends_line}</li>
        <li>Blog sources: <span class='muted'>Coming later</span></li>
      </ul>
    </div>
    """


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
def _require_project(conn, project_id: int) -> dict[str, Any]:
    project = row_to_dict(conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone())
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


@router.get("/projects/{project_id}/connections", response_class=HTMLResponse)
def connections_page(project_id: int):
    A = _ui()
    with connect(DB_PATH) as conn:
        project = _require_project(conn, project_id)
        integrations = get_all_integrations(conn, project_id)
    body = f"""
    <div class='page-head'><h1>Connections · {A.safe(A.site_name(project['domain']))}</h1>
      <a class='btn secondary' href='/projects/{project_id}'>← Back to website</a></div>
    <p class='muted'>Per-website integrations. Credentials stay on the server (service account); only property ids and
      settings are saved here. Recurring checks automatically use these connections.</p>
    {_cards_html(project_id, integrations)}
    """
    return A.html_page(f"Connections · {A.site_name(project['domain'])}", body)


@router.get("/projects/{project_id}/connections/{itype}/edit", response_class=HTMLResponse)
def connections_edit(project_id: int, itype: str):
    if itype not in TYPES:
        raise HTTPException(status_code=404, detail="Unknown integration type")
    A = _ui()
    safe = A.safe
    with connect(DB_PATH) as conn:
        project = _require_project(conn, project_id)
        integ = get_integration(conn, project_id, itype) or {}
    head = (f"<div class='page-head'><h1>{escape(TYPE_LABELS[itype])}</h1>"
            f"<a class='btn secondary' href='/projects/{project_id}/connections'>Cancel</a></div>")
    action = f"/projects/{project_id}/connections/{itype}"

    if itype == "gsc":
        form = f"""
        <form method='post' action='{action}' class='section' style='max-width:620px'>
          <label class='fld'><span>Search Console property</span>
            <input name='property' value='{safe(integ.get('property_value') or '')}' placeholder='sc-domain:example.com or https://example.com/'></label>
          <p class='muted small'>Use the exact property string from Search Console. The server service account must be
            granted access to it (Search Console → Settings → Users and permissions). Saving runs a quick test.</p>
          <button class='btn' type='submit'>Save &amp; test</button>
        </form>"""
    elif itype == "ga4":
        form = f"""
        <form method='post' action='{action}' class='section' style='max-width:620px'>
          <label class='fld'><span>GA4 property</span>
            <input name='property' value='{safe(integ.get('property_value') or '')}' placeholder='properties/123456789'></label>
          <p class='muted small'>Format properties/123456789 (a bare number is accepted too). The server service account
            needs at least Viewer on the property (GA4 Admin → Property Access Management). Saving runs a quick test.</p>
          <button class='btn' type='submit'>Save &amp; test</button>
        </form>"""
    elif itype == "trends":
        try:
            s = json.loads(integ.get("settings_json") or "{}")
        except Exception:
            s = {}
        checked = "checked" if s.get("enabled") else ""
        form = f"""
        <form method='post' action='{action}' class='section' style='max-width:620px'>
          <div class='grid2'>
            <label class='fld'><span>Market / country</span><input name='market' value='{safe(s.get('market') or '')}' placeholder='Switzerland'></label>
            <label class='fld'><span>Language</span><input name='language' value='{safe(s.get('language') or '')}' placeholder='German'></label>
          </div>
          <label class='fld'><span>Seed keywords (comma separated)</span><input name='seed_keywords' value='{safe(", ".join(s.get("seed_keywords") or []))}'></label>
          <label class='fld' style='flex-direction:row;align-items:center;gap:8px;margin-top:6px'>
            <input type='checkbox' name='enabled' value='1' style='width:auto' {checked}> <span>Enabled</span></label>
          <p class='muted small'>Settings only — the Google Trends engine is a later phase. Nothing is fetched yet.</p>
          <button class='btn' type='submit'>Save</button>
        </form>"""
    else:  # blog
        form = ("<div class='section'><p class='muted'>Blog / RSS / Content Sources is a later phase. "
                "This card will let you add RSS feeds and content sources for Blog Opportunities.</p>"
                f"<a class='btn secondary' href='/projects/{project_id}/connections'>Back</a></div>")

    return A.html_page(f"{TYPE_LABELS[itype]} · Connect", head + form)


@router.post("/projects/{project_id}/connections/{itype}")
def connections_save(
    project_id: int, itype: str,
    property: str = Form(""), market: str = Form(""), language: str = Form(""),
    seed_keywords: str = Form(""), enabled: str = Form(""),
):
    if itype not in TYPES:
        raise HTTPException(status_code=404, detail="Unknown integration type")
    with connect(DB_PATH) as conn:
        _require_project(conn, project_id)
        if itype == "gsc":
            prop = property.strip()
            if not prop:
                set_integration(conn, project_id, "gsc", status="not_configured", property_value=None, settings_json=None)
            else:
                status, msg = test_gsc(prop)
                set_integration(conn, project_id, "gsc", status=status, property_value=prop, settings_json=None,
                                last_tested_at=time.strftime("%Y-%m-%d %H:%M:%S"), last_test_status=status, last_test_message=msg)
        elif itype == "ga4":
            raw = property.strip()
            prop = ga4_service._normalize_property(raw) if raw else ""
            if not prop:
                set_integration(conn, project_id, "ga4", status="not_configured", property_value=None, settings_json=None)
            else:
                status, msg = test_ga4(prop)
                set_integration(conn, project_id, "ga4", status=status, property_value=prop, settings_json=None,
                                last_tested_at=time.strftime("%Y-%m-%d %H:%M:%S"), last_test_status=status, last_test_message=msg)
        elif itype == "trends":
            settings = {
                "market": market.strip(), "language": language.strip(),
                "seed_keywords": _split_list(seed_keywords),
                "enabled": str(enabled).strip() in ("1", "on", "true", "yes"),
            }
            status = "enabled" if settings["enabled"] else "not_configured"
            set_integration(conn, project_id, "trends", status=status,
                            property_value=(settings["market"] or None), settings_json=json.dumps(settings))
        # blog: no-op (coming later)
        conn.commit()
    return RedirectResponse(f"/projects/{project_id}/connections", status_code=303)


@router.post("/projects/{project_id}/connections/{itype}/test")
def connections_test(project_id: int, itype: str):
    if itype not in ("gsc", "ga4"):
        raise HTTPException(status_code=404, detail="Test not available for this integration")
    with connect(DB_PATH) as conn:
        _require_project(conn, project_id)
        integ = get_integration(conn, project_id, itype) or {}
        prop = integ.get("property_value")
        if not prop:
            set_integration(conn, project_id, itype, status="not_configured", property_value=None, settings_json=None)
        else:
            status, msg = (test_gsc(prop) if itype == "gsc" else test_ga4(prop))
            set_integration(conn, project_id, itype, status=status, property_value=prop, settings_json=None,
                            last_tested_at=time.strftime("%Y-%m-%d %H:%M:%S"), last_test_status=status, last_test_message=msg)
        conn.commit()
    return RedirectResponse(f"/projects/{project_id}/connections", status_code=303)


@router.post("/projects/{project_id}/connections/{itype}/disconnect")
def connections_disconnect(project_id: int, itype: str):
    if itype not in TYPES:
        raise HTTPException(status_code=404, detail="Unknown integration type")
    with connect(DB_PATH) as conn:
        _require_project(conn, project_id)
        set_integration(conn, project_id, itype, status="not_configured", property_value=None, settings_json=None,
                        last_tested_at=None, last_test_status=None, last_test_message=None)
        conn.commit()
    return RedirectResponse(f"/projects/{project_id}/connections", status_code=303)
