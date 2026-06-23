"""Google Search Console connector (Phase 1 stub).

Real implementation (Phase 2) will use the Search Console API via a service account
or OAuth, reading credentials from the environment. It will report ONLY the metrics
GSC actually provides — Clicks, Impressions, CTR, Average Position — and never invent
"search volume". Until configured, every call returns a graceful not-configured result.
"""
from __future__ import annotations

import os
from typing import Any

# Env vars the real (Phase 2) connector will read. Presence of credentials is what
# flips this connector to "configured"; no network calls happen in Phase 1.
ENV_SERVICE_ACCOUNT_FILE = "GSC_SERVICE_ACCOUNT_FILE"
ENV_CREDENTIALS_JSON = "GSC_CREDENTIALS_JSON"


def is_configured() -> bool:
    return bool(os.environ.get(ENV_SERVICE_ACCOUNT_FILE) or os.environ.get(ENV_CREDENTIALS_JSON))


def status_message() -> str:
    if is_configured():
        return "Search Console connector configured (live query data available in a later phase)."
    return (
        "Search Console connector not configured. Set "
        f"{ENV_SERVICE_ACCOUNT_FILE} (or {ENV_CREDENTIALS_JSON}) on the server and grant the "
        "service account access to the property to enable real query data."
    )


def fetch_query_report(property_url: str | None, *, days: int = 28, **_: Any) -> dict[str, Any]:
    """Return real GSC rows when configured; otherwise a clear not-configured result.

    Shape: {"configured": bool, "message": str, "rows": [ {page_url, query, clicks,
    impressions, ctr, avg_position, opportunity_type, what_found, recommendation}, ... ]}.
    """
    if not is_configured():
        return {"configured": False, "message": status_message(), "rows": []}
    # Phase 2: call the Search Console API here and map to the row shape above.
    return {"configured": True, "message": "Live Search Console fetch is implemented in a later phase.", "rows": []}
