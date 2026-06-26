"""Google Analytics 4 connector (Phase 3 — real).

Reads page/landing-page behavior from the **GA4 Data API v1beta** using a service
account, with credentials taken ONLY from the environment:

    GA4_SERVICE_ACCOUNT_FILE   path to the service-account JSON key file, or
    GA4_CREDENTIALS_JSON       the service-account JSON key as an inline string

It uses the API over REST through the already-present ``google-api-python-client``
(``build("analyticsdata", "v1beta", ...)``) — no extra dependencies, no gRPC.

Reports ONLY real GA4 metrics — sessions, users (totalUsers), views (screenPageViews),
engagement rate, bounce rate, and average engagement time per session (derived from the
real metric ``userEngagementDuration / sessions``). It does NOT pull or invent
conversions, revenue, traffic, or SEO-source data. Every failure path (missing/invalid
credentials, missing library, bad property, 403, quota, timeout) returns a graceful
``{"configured": False, ...}`` so the recurring report is never broken.

Public interface (mirrors search_console_service):
    is_configured() -> bool
    status_message() -> str
    fetch_behavior_report(property_id, *, days=28, row_limit=1000) -> dict
    analyze_rows(rows) -> rows        # sets weak_page_reason / what_found / recommendation
"""
from __future__ import annotations

import datetime as _dt
import json
import os
from typing import Any

ENV_SERVICE_ACCOUNT_FILE = "GA4_SERVICE_ACCOUNT_FILE"
ENV_CREDENTIALS_JSON = "GA4_CREDENTIALS_JSON"
SCOPES = ["https://www.googleapis.com/auth/analytics.readonly"]

# Landing-page behavior is the focus; fall back to page paths only if the landing
# dimension is rejected for compatibility (the report is then labeled "page behavior").
PREFERRED_DIMENSION = "landingPagePlusQueryString"
FALLBACK_DIMENSION = "pagePath"
# Real GA4 Data API metric names, requested in this fixed order.
METRICS = ["sessions", "totalUsers", "screenPageViews", "engagementRate", "bounceRate", "userEngagementDuration"]

# --- Tunable thresholds (named so they're easy to adjust) -------------------- #
DEFAULT_DAYS = 28
DEFAULT_ROW_LIMIT = 1000
MIN_SESSIONS = 20              # traffic gate — below this a page is informational, not "weak"
HIGH_SESSIONS = 100           # "high traffic"; also bumps a task to High priority
HIGH_VIEWS = 200              # "high views"
LOW_ENGAGEMENT_RATE = 0.40    # engagementRate is a 0–1 fraction from GA4
HIGH_BOUNCE_RATE = 0.70       # bounceRate is a 0–1 fraction from GA4
LOW_AVG_ENGAGEMENT_SECONDS = 10.0


# --------------------------------------------------------------------------- #
# Configuration / credentials
# --------------------------------------------------------------------------- #
def is_configured() -> bool:
    f = os.environ.get(ENV_SERVICE_ACCOUNT_FILE)
    if f and os.path.isfile(f):
        return True
    return bool(os.environ.get(ENV_CREDENTIALS_JSON))


def status_message() -> str:
    if is_configured():
        return "GA4 connector configured."
    return (
        f"GA4 connector not configured. Set {ENV_SERVICE_ACCOUNT_FILE} (a path to the service-account JSON key) "
        f"or {ENV_CREDENTIALS_JSON} (the key as inline JSON) on the server, and grant that service account at "
        "least Viewer access to the GA4 property."
    )


def _load_credentials() -> tuple[Any | None, str | None]:
    try:
        from google.oauth2 import service_account  # lazy import
    except Exception:
        return None, "Google API libraries are not installed on the server (google-auth / google-api-python-client)."
    file_path = os.environ.get(ENV_SERVICE_ACCOUNT_FILE)
    raw_json = os.environ.get(ENV_CREDENTIALS_JSON)
    try:
        if file_path and os.path.isfile(file_path):
            return service_account.Credentials.from_service_account_file(file_path, scopes=SCOPES), None
        if raw_json:
            info = json.loads(raw_json)
            return service_account.Credentials.from_service_account_info(info, scopes=SCOPES), None
    except Exception as e:
        return None, f"Could not load GA4 credentials: {e}"
    return None, None


def _normalize_property(prop: str | None) -> str:
    """Accept the GA4 property format ``properties/123456789`` or a bare numeric id."""
    p = str(prop or "").strip()
    if not p:
        return ""
    if p.startswith("properties/"):
        return "properties/" + p[len("properties/"):].strip().strip("/")
    return "properties/" + p.lstrip("/").strip()


def _friendly_error(err: Exception, prop: str) -> str:
    s = str(err)
    low = s.lower()
    if "403" in s or "permission" in low or "does not have" in low or "insufficient" in low:
        return (f"GA4 denied access to “{prop}”. In GA4 Admin → Property Access Management, add the "
                "service-account email with at least Viewer access.")
    if "404" in s or "not found" in low:
        return f"GA4 property “{prop}” was not found. Use the numeric property id in the form properties/123456789."
    if "429" in s or "quota" in low or "rate limit" in low or "resource_exhausted" in low:
        return "GA4 API quota/rate limit reached. Try the recurring run again later."
    if "timed out" in low or "timeout" in low:
        return "GA4 request timed out. Try the recurring run again."
    return f"GA4 request failed: {s[:200]}"


# --------------------------------------------------------------------------- #
# Weak-page analysis (pure — unit-testable without any network)
# --------------------------------------------------------------------------- #
def _pct(v: float) -> str:
    return f"{v * 100:.0f}%"


def _classify(row: dict[str, Any]) -> tuple[str, str, str]:
    sessions = int(row.get("sessions") or 0)
    views = int(row.get("views") or 0)
    er = float(row.get("engagement_rate") or 0.0)
    br = row.get("bounce_rate")
    aet = row.get("avg_engagement_time")
    er_s = _pct(er)
    br_s = _pct(float(br)) if br is not None else None
    aet_s = f"{float(aet):.0f}s" if aet is not None else None

    gated = sessions >= MIN_SESSIONS or views >= HIGH_VIEWS
    if gated:
        if sessions >= HIGH_SESSIONS and er < LOW_ENGAGEMENT_RATE:
            extra = f", {br_s} bounce" if br_s else ""
            return (
                "High traffic, low engagement",
                f"{sessions} sessions but only {er_s} engagement rate{extra}.",
                "High-traffic page with weak engagement — align the intro/above-the-fold with the query intent, "
                "add relevant internal links and a clear call-to-action, and check page speed.",
            )
        if views >= HIGH_VIEWS and er < LOW_ENGAGEMENT_RATE:
            return (
                "High views, poor engagement",
                f"{views} views but only {er_s} engagement rate.",
                "Lots of views but weak engagement — improve content relevance and structure, surface the key "
                "answer earlier, and strengthen internal links to related pages.",
            )
        triggers = []
        if br is not None and float(br) > HIGH_BOUNCE_RATE:
            triggers.append(f"{br_s} bounce")
        if aet is not None and float(aet) < LOW_AVG_ENGAGEMENT_SECONDS:
            triggers.append(f"{aet_s} avg engagement/session")
        if er < LOW_ENGAGEMENT_RATE:
            triggers.append(f"{er_s} engagement")
        if triggers:
            return (
                "Weak landing page",
                f"{sessions} sessions with " + ", ".join(triggers) + ".",
                "Weak landing-page behavior — match the page to the search intent, improve the first screen, add "
                "internal links and a CTA, and reduce friction (speed, intrusive popups).",
            )

    # Not weak: either below the traffic gate (low data) or within a healthy range.
    summary = f"{sessions} sessions, {views} views, {er_s} engagement rate"
    if not gated:
        return ("", summary + " — below the minimum traffic threshold for a behavior signal.", "")
    return ("", summary + " — within a healthy range.", "")


def analyze_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for r in rows:
        reason, found, rec = _classify(r)
        r["weak_page_reason"] = reason
        r["what_found"] = found
        r["recommendation"] = rec
    return rows


# --------------------------------------------------------------------------- #
# Fetch
# --------------------------------------------------------------------------- #
def _parse_response(resp: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in (resp.get("rows") or []):
        dims = r.get("dimensionValues") or []
        page = (dims[0].get("value") if dims else "") or ""
        vals = [(mv.get("value") if isinstance(mv, dict) else None) for mv in (r.get("metricValues") or [])]

        def num(i: int) -> float | None:
            try:
                return float(vals[i])
            except (IndexError, TypeError, ValueError):
                return None

        sessions = int(num(0) or 0)
        ued = num(5)
        out.append({
            "page_url": page,
            "sessions": sessions,
            "users": int(num(1) or 0),
            "views": int(num(2) or 0),
            "engagement_rate": num(3) if num(3) is not None else 0.0,
            "bounce_rate": num(4),
            # Average engagement time PER SESSION, derived from the real userEngagementDuration metric.
            "avg_engagement_time": (ued / sessions) if (ued is not None and sessions > 0) else None,
        })
    return out


def fetch_behavior_report(
    property_id: str | None, *, days: int = DEFAULT_DAYS, row_limit: int = DEFAULT_ROW_LIMIT,
    credentials: Any = None, start_date: str | None = None, end_date: str | None = None, **_: Any
) -> dict[str, Any]:
    """Fetch GA4 behavior rows for the property over the last ``days``.

    Returns ``{"configured", "message", "rows", "dimension", "dimension_label"}``.
    ``dimension_label`` is "landing page" normally, or "page" when it fell back to
    ``pagePath``. Never raises.
    """
    none_result = {"rows": [], "dimension": None, "dimension_label": None}
    prop = _normalize_property(property_id)
    if not prop:
        return {"configured": is_configured(), "message": "No GA4 property was set on this recurring run.", **none_result}

    # OAuth credentials (Phase 4.1) take precedence; otherwise fall back to the service account.
    if credentials is not None:
        creds = credentials
    else:
        creds, err = _load_credentials()
        if creds is None:
            return {"configured": False, "message": err or status_message(), **none_result}

    try:
        from googleapiclient.discovery import build  # lazy import

        service = build("analyticsdata", "v1beta", credentials=creds, cache_discovery=False)
    except Exception as e:
        return {"configured": False, "message": _friendly_error(e, prop), **none_result}

    if start_date and end_date:
        start_iso, end_iso = str(start_date), str(end_date)
    else:
        end = _dt.date.today()
        start_iso, end_iso = (end - _dt.timedelta(days=max(1, int(days)))).isoformat(), end.isoformat()

    def _query(dimension: str) -> dict[str, Any]:
        body = {
            "dimensions": [{"name": dimension}],
            "metrics": [{"name": m} for m in METRICS],
            "dateRanges": [{"startDate": start_iso, "endDate": end_iso}],
            "orderBys": [{"metric": {"metricName": "sessions"}, "desc": True}],
            "limit": max(1, int(row_limit)),
        }
        return service.properties().runReport(property=prop, body=body).execute()

    dimension = PREFERRED_DIMENSION
    try:
        resp = _query(PREFERRED_DIMENSION)
    except Exception:
        # Graceful fallback to page paths if the landing-page dimension is rejected.
        try:
            resp = _query(FALLBACK_DIMENSION)
            dimension = FALLBACK_DIMENSION
        except Exception as e_fb:
            return {"configured": False, "message": _friendly_error(e_fb, prop), **none_result}

    rows = _parse_response(resp)
    analyze_rows(rows)
    label = "landing page" if dimension == PREFERRED_DIMENSION else "page"
    return {
        "configured": True,
        "message": f"Fetched {len(rows)} {label} rows for {prop} over the last {days} days.",
        "rows": rows,
        "dimension": dimension,
        "dimension_label": label,
    }
