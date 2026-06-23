"""External data connectors for the Off-Page / Recurring SEO module.

Each connector exposes a uniform, dependency-light interface:

    is_configured() -> bool
    status_message() -> str
    fetch_*(...) -> dict   # always returns {"configured": bool, "message": str, "rows": [...]}

Phase 1 ships these as *stubs* that report "not configured" so the recurring report
always renders. Real Google Search Console / GA4 / Trends logic lands in later phases
behind the SAME interface, so nothing else has to change. No fake data is ever returned.
"""
