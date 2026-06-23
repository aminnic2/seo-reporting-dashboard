"""Google Analytics 4 connector (Phase 1 stub).

Real implementation (Phase 3) will use the GA4 Data API via a service account, reading
credentials from the environment, to surface engagement/bounce/weak-page behavior.
Until configured, every call returns a graceful not-configured result.
"""
from __future__ import annotations

import os
from typing import Any

ENV_SERVICE_ACCOUNT_FILE = "GA4_SERVICE_ACCOUNT_FILE"
ENV_CREDENTIALS_JSON = "GA4_CREDENTIALS_JSON"


def is_configured() -> bool:
    return bool(os.environ.get(ENV_SERVICE_ACCOUNT_FILE) or os.environ.get(ENV_CREDENTIALS_JSON))


def status_message() -> str:
    if is_configured():
        return "GA4 connector configured (live behavior data available in a later phase)."
    return (
        "GA4 connector not configured. Set "
        f"{ENV_SERVICE_ACCOUNT_FILE} (or {ENV_CREDENTIALS_JSON}) on the server and grant the "
        "service account access to the GA4 property to enable real behavior data."
    )


def fetch_behavior_report(property_id: str | None, *, days: int = 28, **_: Any) -> dict[str, Any]:
    """Return real GA4 rows when configured; otherwise a clear not-configured result.

    Shape: {"configured": bool, "message": str, "rows": [ {page_url, sessions,
    engagement_rate, bounce_rate, avg_engagement_time, conversions, weak_page_reason,
    what_found, recommendation}, ... ]}.
    """
    if not is_configured():
        return {"configured": False, "message": status_message(), "rows": []}
    # Phase 3: call the GA4 Data API here and map to the row shape above.
    return {"configured": True, "message": "Live GA4 fetch is implemented in a later phase.", "rows": []}
