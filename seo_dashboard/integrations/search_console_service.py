"""Google Search Console connector (Phase 2 — real).

Reads query data from the Search Console API using a **service account**, with
credentials taken ONLY from the environment:

    GSC_SERVICE_ACCOUNT_FILE   path to the service-account JSON key file, or
    GSC_CREDENTIALS_JSON       the service-account JSON key as an inline string

Reports ONLY the metrics Search Console actually provides — **Clicks, Impressions, CTR,
Average Position** — and NEVER invents "search volume". Every failure path (missing or
invalid credentials, missing library, bad/unauthorized property, 403, 404, quota, timeout)
returns a graceful ``{"configured": False, "message": "...", "rows": []}`` so the recurring
report is never broken.

Public interface (unchanged shape, used by recurring.py):
    is_configured() -> bool
    status_message() -> str
    fetch_query_report(property_url, *, days=28, row_limit=1000) -> dict
    analyze_rows(rows) -> rows        # sets opportunity_type / what_found / recommendation
"""
from __future__ import annotations

import datetime as _dt
import json
import os
from collections import defaultdict
from typing import Any

ENV_SERVICE_ACCOUNT_FILE = "GSC_SERVICE_ACCOUNT_FILE"
ENV_CREDENTIALS_JSON = "GSC_CREDENTIALS_JSON"
SCOPES = ["https://www.googleapis.com/auth/webmasters.readonly"]

# --- Tunable thresholds (named so they're easy to adjust) -------------------- #
DEFAULT_DAYS = 28
DEFAULT_ROW_LIMIT = 1000
MIN_IMPRESSIONS_LOW_CTR = 50        # need enough impressions before "low CTR" is meaningful
MIN_IMPRESSIONS_STRIKING = 30
LOW_CTR_FACTOR = 0.5                # flag if CTR < 0.5 × expected-CTR-for-position
STRIKING_MIN_POS = 10.0            # exclusive — page 2 starts ~ position 11
STRIKING_MAX_POS = 20.0
CANNIBAL_MIN_IMPRESSIONS = 5       # ignore noise pages when detecting cannibalization
HIGH_IMPRESSIONS = 300             # opportunity at/above this becomes a High-priority task

# Rough organic position → expected CTR curve (page 1). Used ONLY to detect
# under-performing CTR; it is never shown to the user as a metric.
_EXPECTED_CTR = {1: 0.28, 2: 0.15, 3: 0.10, 4: 0.07, 5: 0.05, 6: 0.04, 7: 0.035, 8: 0.03, 9: 0.025, 10: 0.02}


def _expected_ctr(position: float) -> float:
    p = int(round(position or 0))
    if p < 1:
        p = 1
    if p > 10:
        return 0.015
    return _EXPECTED_CTR.get(p, 0.02)


# --------------------------------------------------------------------------- #
# Configuration / credentials
# --------------------------------------------------------------------------- #
def is_configured() -> bool:
    """True if credentials are present in the environment (validity is checked at fetch)."""
    f = os.environ.get(ENV_SERVICE_ACCOUNT_FILE)
    if f and os.path.isfile(f):
        return True
    return bool(os.environ.get(ENV_CREDENTIALS_JSON))


def status_message() -> str:
    if is_configured():
        return "Search Console connector configured."
    return (
        f"Search Console connector not configured. Set {ENV_SERVICE_ACCOUNT_FILE} (a path to the "
        f"service-account JSON key) or {ENV_CREDENTIALS_JSON} (the key as inline JSON) on the server, "
        "and grant that service account access to the property in Search Console."
    )


def _load_credentials() -> tuple[Any | None, str | None]:
    """(credentials, error_message). Both None means 'no credentials configured'."""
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
    except Exception as e:  # malformed key / unreadable file
        return None, f"Could not load Search Console credentials: {e}"
    return None, None


def _normalize_property(prop: str | None) -> str:
    """Accept both Search Console property formats:
      * domain property:      sc-domain:example.com
      * URL-prefix property:  https://example.com/
    A bare domain (example.com) is treated as a domain property."""
    p = str(prop or "").strip()
    if not p:
        return ""
    if p.startswith("sc-domain:"):
        return "sc-domain:" + p[len("sc-domain:"):].strip().lstrip("/")
    if p.startswith(("http://", "https://")):
        return p if p.endswith("/") else p + "/"
    return "sc-domain:" + p


def _friendly_error(err: Exception, prop: str) -> str:
    s = str(err)
    low = s.lower()
    if "403" in s or "permission" in low or "insufficient" in low or "does not have" in low:
        return (f"Search Console denied access to “{prop}”. In Search Console → Settings → Users and "
                "permissions, add the service-account email and grant it access to this property.")
    if "404" in s or "not found" in low:
        return f"Search Console property “{prop}” was not found. Check the exact property string (sc-domain:… or https://…/)."
    if "429" in s or "quota" in low or "rate limit" in low or "rateLimitExceeded" in s:
        return "Search Console API quota/rate limit reached. Try the recurring run again later."
    if "timed out" in low or "timeout" in low:
        return "Search Console request timed out. Try the recurring run again."
    return f"Search Console request failed: {s[:200]}"


# --------------------------------------------------------------------------- #
# Opportunity analysis (pure — unit-testable without any network)
# --------------------------------------------------------------------------- #
def _classify(row: dict[str, Any], cannibal_queries: set[str]) -> tuple[str, str, str]:
    query = str(row.get("query") or "")
    clicks = int(row.get("clicks") or 0)
    impr = int(row.get("impressions") or 0)
    ctr = float(row.get("ctr") or 0.0)
    pos = float(row.get("avg_position") or 0.0)
    ctr_pct = f"{ctr * 100:.1f}%"
    pos_s = f"{pos:.1f}"

    if query and query in cannibal_queries:
        return (
            "Cannibalization",
            f"“{query}” ranks with multiple pages (this one at avg position {pos_s}, {impr} impressions).",
            "Choose one primary page for this query; differentiate or consolidate the others and add internal "
            "links from the secondary pages to the primary one (or set a canonical).",
        )
    if STRIKING_MIN_POS < pos <= STRIKING_MAX_POS and impr >= MIN_IMPRESSIONS_STRIKING:
        return (
            "Striking distance",
            f"“{query}” sits on page 2 (avg position {pos_s}) with {impr} impressions and {clicks} clicks.",
            "Strengthen this page for the query (content depth, title/H1 alignment) and add internal links with "
            "relevant anchor text to push it onto page 1.",
        )
    if pos and pos <= 10 and impr >= MIN_IMPRESSIONS_LOW_CTR and ctr < LOW_CTR_FACTOR * _expected_ctr(pos):
        return (
            "Low CTR",
            f"“{query}” ranks well (avg position {pos_s}) with {impr} impressions but only {ctr_pct} CTR — "
            "below expectation for this position.",
            "Improve the title tag and meta description to match the query intent, make the snippet more "
            "compelling, and consider structured data to stand out.",
        )
    return ("", f"“{query}” — {clicks} clicks, {impr} impressions, {ctr_pct} CTR, avg position {pos_s}.", "")


def analyze_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Set opportunity_type / what_found / recommendation on each row in place."""
    pages_by_query: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        if int(r.get("impressions") or 0) >= CANNIBAL_MIN_IMPRESSIONS and r.get("query"):
            pages_by_query[str(r["query"])].add(str(r.get("page_url") or ""))
    cannibal_queries = {q for q, pages in pages_by_query.items() if len(pages) >= 2}
    for r in rows:
        otype, found, rec = _classify(r, cannibal_queries)
        r["opportunity_type"] = otype
        r["what_found"] = found
        r["recommendation"] = rec
    return rows


# --------------------------------------------------------------------------- #
# Fetch
# --------------------------------------------------------------------------- #
def fetch_query_report(
    property_url: str | None, *, days: int = DEFAULT_DAYS, row_limit: int = DEFAULT_ROW_LIMIT,
    credentials: Any = None, start_date: str | None = None, end_date: str | None = None, **_: Any
) -> dict[str, Any]:
    """Fetch query×page rows from Search Console for the property over the last ``days``.

    Returns ``{"configured": bool, "message": str, "rows": [...]}``. Each row has
    page_url, query, clicks, impressions, ctr (0–1 fraction), avg_position, plus the
    analyzed opportunity_type / what_found / recommendation. Never raises.
    """
    prop = _normalize_property(property_url)
    if not prop:
        return {"configured": is_configured(), "message": "No Search Console property was set on this recurring run.", "rows": []}

    # OAuth credentials (Phase 4.1) take precedence; otherwise fall back to the service account.
    if credentials is not None:
        creds = credentials
    else:
        creds, err = _load_credentials()
        if creds is None:
            return {"configured": False, "message": err or status_message(), "rows": []}

    try:
        from googleapiclient.discovery import build  # lazy import

        service = build("searchconsole", "v1", credentials=creds, cache_discovery=False)
        if start_date and end_date:
            start_iso, end_iso = str(start_date), str(end_date)
        else:
            end = _dt.date.today()
            start_iso, end_iso = (end - _dt.timedelta(days=max(1, int(days)))).isoformat(), end.isoformat()
        body = {
            "startDate": start_iso,
            "endDate": end_iso,
            "dimensions": ["page", "query"],
            "rowLimit": max(1, int(row_limit)),
            "dataState": "final",
        }
        resp = service.searchanalytics().query(siteUrl=prop, body=body).execute()
    except Exception as e:  # missing lib, auth, 403/404, quota, timeout, network…
        return {"configured": False, "message": _friendly_error(e, prop), "rows": []}

    rows: list[dict[str, Any]] = []
    for r in (resp.get("rows") or []):
        keys = r.get("keys") or []
        rows.append({
            "page_url": keys[0] if len(keys) > 0 else "",
            "query": keys[1] if len(keys) > 1 else "",
            "clicks": int(r.get("clicks") or 0),
            "impressions": int(r.get("impressions") or 0),
            "ctr": float(r.get("ctr") or 0.0),
            "avg_position": float(r.get("position") or 0.0),
        })
    analyze_rows(rows)
    return {
        "configured": True,
        "message": f"Fetched {len(rows)} query×page rows for {prop} over the last {days} days.",
        "rows": rows,
    }
