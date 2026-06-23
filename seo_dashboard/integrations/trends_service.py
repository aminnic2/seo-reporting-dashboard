"""Google Trends connector (Phase 1 stub).

Real implementation (Phase 4) will use an isolated, failure-tolerant client (e.g.
pytrends). Because that source is unofficial and rate-limited, it stays OFF unless
explicitly enabled, is wrapped in try/except, and never blocks the report. Until
enabled, every call returns a graceful not-configured result. No fake trends.
"""
from __future__ import annotations

import os
from typing import Any

# Trends is opt-in: it only activates when explicitly enabled on the server.
ENV_ENABLED = "TRENDS_ENABLED"


def is_configured() -> bool:
    return str(os.environ.get(ENV_ENABLED, "")).strip().lower() in ("1", "true", "yes", "on")


def status_message() -> str:
    if is_configured():
        return "Google Trends connector enabled (live trend data available in a later phase)."
    return (
        "Google Trends connector not configured. Set "
        f"{ENV_ENABLED}=true on the server to enable the (later-phase) Trends connector."
    )


def fetch_trends_report(
    *, niche: str | None = None, keywords: list[str] | None = None, region: str | None = None, **_: Any
) -> dict[str, Any]:
    """Return real trend rows when enabled; otherwise a clear not-configured result.

    Shape: {"configured": bool, "message": str, "rows": [ {keyword, trend_direction,
    region, timeframe, what_found, recommendation, suggested_action}, ... ]}.
    """
    if not is_configured():
        return {"configured": False, "message": status_message(), "rows": []}
    # Phase 4: query the isolated Trends client here and map to the row shape above.
    return {"configured": True, "message": "Live Trends fetch is implemented in a later phase.", "rows": []}
