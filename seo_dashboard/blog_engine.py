"""Blog Opportunities engine (Phase 5, recalibrated in 5.1).

Generates data-backed blog / content opportunities from rows ALREADY stored for a
recurring run (GSC query checks + GA4 behavior checks) and the baseline On-Page audit
(pages / tasks / internal-link evidence). Never calls GSC/GA4 live and never invents
metrics — every opportunity cites real stored evidence.

5.1 changes (display + ranking only; no protected GSC/GA4 thresholds touched):
  * GSC/GA4 evidence-backed opportunities are scored ABOVE audit-only ones, and audit-only
    is capped so it can't crowd out real-demand opportunities.
  * Priority is RANK-BASED (High = the strongest few), so it is never "all High".
  * Each candidate carries a PROPOSED url (a new /blog/ slug, never a live page) and the
    EXISTING target page separately, so the UI can label them correctly.
  * When a page has both audit and GSC/GA4 evidence, the source is marked "Mixed".

No AI-written articles, no search-volume invention, no scraping — only SEO briefs/actions.
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

from .db import row_to_dict, rows_to_dicts

# --- Tunable blog ranking (independent of GSC/GA4 thresholds) ---------------- #
MAX_OPPORTUNITIES = 30
AUDIT_ONLY_CAP = 10          # absolute ceiling for audit-only ideas
AUDIT_FLOOR = 3              # always allow a few audit ideas, even with little GSC/GA4 evidence
CONTENT_CHECK_TYPES = {
    "internal_linking_anchors", "readability_score", "text_relevance_input",
    "text_html_ratio", "keyword_density", "better_keyword_suggestion", "current_optimized_keyword",
}
_STOP = {"the", "and", "for", "with", "your", "you", "from", "this", "that", "are", "best",
         "how", "what", "why", "www", "com", "http", "https", "html"}


def _norm(s: Any) -> str:
    return re.sub(r"\s+", " ", str(s or "").strip().lower())


def _slug(s: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(s or "").lower()).strip("-")[:60] or "topic"


def _path(u: Any) -> str:
    return (urlparse(str(u or "")).path or "/") or "/"


def _tokens(s: Any) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", str(s or "").lower()) if len(t) > 2 and t not in _STOP}


def _related_pages(pages: list[dict[str, Any]], keyword: str, exclude_url: str | None, limit: int = 3) -> list[str]:
    kw = _tokens(keyword)
    if not kw:
        return []
    scored = []
    for p in pages:
        url = str(p.get("url") or "")
        if not url or url == exclude_url:
            continue
        overlap = len(kw & (_tokens(p.get("title")) | _tokens(p.get("h1")) | _tokens(_path(url))))
        if overlap:
            scored.append((overlap, url))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [u for _, u in scored[:limit]]


def _links_text(related: list[str], target_page: str | None) -> str:
    parts = []
    if related:
        parts.append("Link from: " + ", ".join(_path(u) for u in related))
    if target_page:
        parts.append(f"Link to: {_path(target_page)}")
    return " · ".join(parts) or "Add internal links from relevant existing pages with descriptive anchor text."


def _brief(title: str, intent_kw: str, related_queries: list[str], target_page: str | None) -> str:
    lines = [f"Working title: {title}",
             f"Search intent: directly answer “{intent_kw}” in the opening section."]
    subs = [q for q in related_queries if _norm(q) != _norm(intent_kw)][:6]
    if subs:
        lines.append("Suggested sections:")
        lines += [f"- {q}" for q in subs]
    else:
        lines.append("Suggested sections: definition, how-to / steps, examples, common questions (FAQ).")
    if target_page:
        lines.append(f"- Add an internal link to {_path(target_page)} with relevant anchor text.")
    lines.append("Deliverable: an SEO content brief/outline for a writer — not an auto-generated article.")
    return "\n".join(lines)


def _candidate(**kw: Any) -> dict[str, Any]:
    kw.setdefault("suggested_title", kw.get("blog_topic"))
    kw.setdefault("external_link_suggestions", "Cite 1–2 authoritative industry sources (no link spam).")
    kw.setdefault("done", "No")
    kw.setdefault("target_page", None)
    # PROPOSED url is always a new /blog/ slug — never a live page.
    kw["suggested_url"] = f"/blog/{_slug(kw.get('target_keyword'))}"
    return kw


# --------------------------------------------------------------------------- #
# Generation
# --------------------------------------------------------------------------- #
def generate(conn, recurring_run_id: int, project_id: int, baseline_run_id: int | None) -> list[dict[str, Any]]:
    gsc = rows_to_dicts(conn.execute(
        "SELECT * FROM gsc_query_checks WHERE recurring_run_id = ?", (recurring_run_id,)).fetchall())
    ga4 = rows_to_dicts(conn.execute(
        "SELECT * FROM ga4_behavior_checks WHERE recurring_run_id = ?", (recurring_run_id,)).fetchall())

    pages: list[dict[str, Any]] = []
    tasks: list[dict[str, Any]] = []
    if baseline_run_id:
        try:
            pages = rows_to_dicts(conn.execute(
                "SELECT id, url, title, h1, word_count FROM pages WHERE run_id = ?", (baseline_run_id,)).fetchall())
            tasks = rows_to_dicts(conn.execute(
                "SELECT t.*, p.url, p.title FROM tasks t LEFT JOIN pages p ON p.id = t.page_id WHERE t.run_id = ?",
                (baseline_run_id,)).fetchall())
        except Exception:
            pass

    queries_by_page: dict[str, list[str]] = {}
    for g in gsc:
        if g.get("query"):
            queries_by_page.setdefault(str(g.get("page_url") or ""), []).append(str(g["query"]))

    cands: list[dict[str, Any]] = []

    # 1) Striking distance (GSC) — strongest real-demand signal.
    for g in gsc:
        if str(g.get("opportunity_type")) != "Striking distance" or not g.get("query"):
            continue
        q = str(g["query"]).strip()
        impr = int(g.get("impressions") or 0)
        pos = float(g.get("avg_position") or 0.0)
        page = str(g.get("page_url") or "")
        score = 40 + min(impr / 20.0, 30) + max(0.0, (20.0 - pos)) * 2
        cands.append(_candidate(
            blog_topic=f"Supporting guide: {q}", target_keyword=q, source="GSC", score=score, target_page=page,
            search_demand_evidence=f"Striking distance — “{q}” at avg position {pos:.1f} with {impr} impressions.",
            internal_links_to_add=_links_text(_related_pages(pages, q, page), page),
            suggested_anchor_text=q,
            suggested_outline=_brief(f"Supporting guide: {q}", q, queries_by_page.get(page, []), page),
            recommendation=(f"“{q}” is on page 2 ({pos:.1f}) with real demand ({impr} impressions). A focused supporting "
                            "article + internal links can lift the target page onto page 1."),
            next_action="Draft the content brief and assign a writer.", _key=_norm(q),
        ))

    # 2) Low CTR (GSC).
    for g in gsc:
        if str(g.get("opportunity_type")) != "Low CTR" or not g.get("query"):
            continue
        q = str(g["query"]).strip()
        impr = int(g.get("impressions") or 0)
        pos = float(g.get("avg_position") or 0.0)
        page = str(g.get("page_url") or "")
        score = 35 + min(impr / 20.0, 30)
        cands.append(_candidate(
            blog_topic=f"Improve intent match for: {q}", target_keyword=q, source="GSC", score=score, target_page=page,
            search_demand_evidence=f"Low CTR — “{q}” at position {pos:.1f} with {impr} impressions but weak CTR.",
            internal_links_to_add=_links_text(_related_pages(pages, q, page), page),
            suggested_anchor_text=q,
            suggested_outline=_brief(f"Intent-matched section for: {q}", q, queries_by_page.get(page, []), page),
            recommendation=(f"The page ranks for “{q}” ({impr} impressions) but loses clicks. Tighten the title/intro to "
                            "the query intent and add a supporting section to recover CTR."),
            next_action="Align the page title/intro to the query; add a supporting content section.", _key=_norm(q),
        ))

    # 3) Cannibalization (GSC).
    cannibal: dict[str, dict[str, Any]] = {}
    for g in gsc:
        if str(g.get("opportunity_type")) != "Cannibalization" or not g.get("query"):
            continue
        c = cannibal.setdefault(_norm(g["query"]), {"q": str(g["query"]), "pages": set(), "impr": 0})
        c["pages"].add(str(g.get("page_url") or ""))
        c["impr"] += int(g.get("impressions") or 0)
    for c in cannibal.values():
        n = len([p for p in c["pages"] if p])
        score = 35 + min(c["impr"] / 20.0, 25) + 5 * max(0, n - 1)
        cands.append(_candidate(
            blog_topic=f"Consolidate topic authority: {c['q']}", target_keyword=c["q"], source="GSC", score=score,
            search_demand_evidence=f"Cannibalization — “{c['q']}” ranks across {n} pages ({c['impr']} impressions total).",
            internal_links_to_add="Pick one primary page; link the competing pages to it (or set canonical).",
            suggested_anchor_text=c["q"],
            suggested_outline=_brief(f"Pillar/cluster plan for: {c['q']}", c["q"], [], None),
            recommendation=(f"{n} pages compete for “{c['q']}”, splitting authority. Choose a primary page and use a "
                            "supporting article + internal links to consolidate."),
            next_action="Choose the primary page and add clarifying internal links.", _key=_norm(c["q"]),
        ))

    # 4) GA4 weak page — real behavior signal (ranked with GSC, above audit-only).
    for a in ga4:
        if not a.get("weak_page_reason"):
            continue
        page = str(a.get("page_url") or "")
        sessions = int(a.get("sessions") or 0)
        er = float(a.get("engagement_rate") or 0.0)
        topic = (_path(page).strip("/").split("/")[-1] or "page").replace("-", " ") or "page"
        score = 38 + min(sessions / 5.0, 30) + max(0.0, (0.40 - er)) * 50
        cands.append(_candidate(
            blog_topic=f"Strengthen engagement for: {topic}", target_keyword=topic, source="GA4", score=score, target_page=page,
            search_demand_evidence=f"GA4 {a.get('weak_page_reason')} — {sessions} sessions, {er*100:.0f}% engagement on {_path(page)}.",
            internal_links_to_add=_links_text(_related_pages(pages, topic, page), page),
            suggested_anchor_text=topic,
            suggested_outline=_brief(f"Engagement-focused support for: {topic}", topic, queries_by_page.get(page, []), page),
            recommendation=(f"{_path(page)} gets traffic ({sessions} sessions) but weak engagement ({er*100:.0f}%). A "
                            "clearer intent match + supporting content and internal links can help."),
            next_action="Improve above-the-fold intent match; add supporting content + internal links.", _key=_norm("ga4:" + page),
        ))

    # 5) Audit-based content tasks — lower base; capped below so they don't dominate.
    for t in tasks:
        ct = str(t.get("check_type") or "")
        if ct not in CONTENT_CHECK_TYPES:
            continue
        if str(t.get("done") or "").strip().lower() in ("yes", "done", "true"):
            continue
        page = str(t.get("url") or "")
        topic = str(t.get("title") or "").strip() or (_path(page).strip("/").split("/")[-1] or "page").replace("-", " ")
        pr = str(t.get("priority") or "").strip()
        score = (22 if pr in ("High", "Critical") else 12) + 8
        cands.append(_candidate(
            blog_topic=f"Content improvement: {topic}", target_keyword=topic, source="Audit", score=score, target_page=page,
            search_demand_evidence=f"On-page audit: {t.get('issue') or ct} on {_path(page)} — {t.get('what_found') or ''}".strip(),
            internal_links_to_add=_links_text(_related_pages(pages, topic, page), page),
            suggested_anchor_text=topic,
            suggested_outline=_brief(f"Content plan: {topic}", topic, queries_by_page.get(page, []), page),
            recommendation=(f"The audit flagged “{t.get('issue') or ct}” ({pr or 'Medium'}). Stronger, better-linked "
                            "content addresses the issue and supports the page."),
            next_action=str(t.get("recommendation") or "Expand/strengthen the page content and internal links."),
            _key=_norm("audit:" + page + ":" + ct),
        ))

    return _select_and_prioritize(cands)


def _select_and_prioritize(cands: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Dedupe, mark Mixed (shared page), cap audit-only, cap total, then assign rank-based
    priority so High = the strongest few (never 'all High')."""
    # 1) which source types touch each page (for Mixed labeling)
    page_sources: dict[str, set[str]] = {}
    for c in cands:
        p = c.get("target_page")
        if p:
            page_sources.setdefault(p, set()).add(str(c.get("source")))

    # 2) dedupe by key (highest score wins)
    by_key: dict[str, dict[str, Any]] = {}
    for c in cands:
        k = c.get("_key") or _norm(c.get("target_keyword"))
        if k not in by_key or (c.get("score") or 0) > (by_key[k].get("score") or 0):
            by_key[k] = c
    items = list(by_key.values())

    # 3) Mixed when a page has audit + GSC/GA4 evidence
    for c in items:
        p = c.get("target_page")
        if p and len(page_sources.get(p, set())) >= 2:
            c["source"] = "Mixed"

    # 4) cap audit-only so it can't crowd out real-demand opportunities (Mixed escapes the cap).
    #    When GSC/GA4-backed opportunities exist, tie the audit ceiling to how many there are;
    #    when none exist, audit is the main source so allow up to the absolute cap.
    audit_only = sorted((c for c in items if c.get("source") == "Audit"), key=lambda c: -(c.get("score") or 0))
    others = [c for c in items if c.get("source") != "Audit"]
    audit_cap = min(AUDIT_ONLY_CAP, max(AUDIT_FLOOR, len(others))) if others else AUDIT_ONLY_CAP
    items = others + audit_only[:audit_cap]

    # 5) global sort + cap
    items.sort(key=lambda c: (-(c.get("score") or 0), _norm(c.get("target_keyword"))))
    items = items[:MAX_OPPORTUNITIES]

    # 6) rank-based priority (High = top ~25% capped at 8; Medium = next ~40%; rest Low)
    n = len(items)
    if n:
        high_cut = min(8, max(1, round(n * 0.25)))
        med_cut = high_cut + max(1, round(n * 0.40))
        for i, c in enumerate(items):
            c["priority"] = "High" if i < high_cut else ("Medium" if i < med_cut else "Low")
    return items
