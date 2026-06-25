"""Blog Opportunities engine (Phase 5).

Generates data-backed blog / content opportunities from rows ALREADY stored for a
recurring run (GSC query checks + GA4 behavior checks) and the baseline On-Page audit
(pages / tasks / internal-link evidence). It never calls GSC/GA4 live and never invents
metrics — every opportunity cites real stored evidence. Output is a deterministic,
explainable, deduped, capped list of candidate dicts; DB storage + task creation live in
recurring.py.

No AI-written articles, no search-volume invention, no scraping — only SEO briefs/actions.
The scoring here is NEW and independent of the protected GSC/GA4 thresholds.
"""
from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlparse

from .db import row_to_dict, rows_to_dicts

# --- Tunable blog scoring (independent of GSC/GA4 thresholds) ----------------- #
MAX_OPPORTUNITIES = 30
HIGH_SCORE = 60
MEDIUM_SCORE = 30
# audit check types that map to a content opportunity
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


def _priority(score: float) -> str:
    if score >= HIGH_SCORE:
        return "High"
    if score >= MEDIUM_SCORE:
        return "Medium"
    return "Low"


def _related_pages(pages: list[dict[str, Any]], keyword: str, exclude_url: str | None, limit: int = 3) -> list[str]:
    """Existing audit pages whose title/h1/url share tokens with the keyword — real pages to
    link FROM. Deterministic (token overlap, then by id)."""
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
    return kw


# --------------------------------------------------------------------------- #
# Generation
# --------------------------------------------------------------------------- #
def generate(conn, recurring_run_id: int, project_id: int, baseline_run_id: int | None) -> list[dict[str, Any]]:
    """Return a deduped, scored, capped list of blog-opportunity candidate dicts. Never raises
    on a single bad source — each block is best-effort and additive."""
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
            pages, tasks = pages, tasks

    # queries grouped per page (for content-brief subsections + cluster context)
    queries_by_page: dict[str, list[str]] = {}
    for g in gsc:
        if g.get("query"):
            queries_by_page.setdefault(str(g.get("page_url") or ""), []).append(str(g["query"]))

    cands: list[dict[str, Any]] = []

    # 1) Striking distance — supporting content to push the target page toward page 1.
    for g in gsc:
        if str(g.get("opportunity_type")) != "Striking distance":
            continue
        q = str(g.get("query") or "").strip()
        if not q:
            continue
        impr = int(g.get("impressions") or 0)
        pos = float(g.get("avg_position") or 0.0)
        page = str(g.get("page_url") or "")
        score = 30 + min(impr / 20.0, 30) + max(0.0, (20.0 - pos)) * 2
        cands.append(_candidate(
            blog_topic=f"Supporting guide: {q}", target_keyword=q, source="GSC",
            search_demand_evidence=f"Striking distance — “{q}” at avg position {pos:.1f} with {impr} impressions.",
            suggested_url=f"/blog/{_slug(q)}", target_page=page,
            internal_links_to_add=_links_text(_related_pages(pages, q, page), page),
            suggested_anchor_text=q, priority=_priority(score), score=score,
            suggested_outline=_brief(f"Supporting guide: {q}", q, queries_by_page.get(page, []), page),
            recommendation=(f"Why: “{q}” is on page 2 ({pos:.1f}) with real demand ({impr} impressions). A focused "
                            "supporting article + internal links can lift the target page onto page 1."),
            next_action="Draft the content brief and assign a writer.", _key=_norm(q),
        ))

    # 2) Low CTR — content/intent support for a page that ranks but under-earns clicks.
    for g in gsc:
        if str(g.get("opportunity_type")) != "Low CTR":
            continue
        q = str(g.get("query") or "").strip()
        if not q:
            continue
        impr = int(g.get("impressions") or 0)
        pos = float(g.get("avg_position") or 0.0)
        page = str(g.get("page_url") or "")
        score = 25 + min(impr / 20.0, 30)
        cands.append(_candidate(
            blog_topic=f"Improve intent match for: {q}", target_keyword=q, source="GSC",
            search_demand_evidence=f"Low CTR — “{q}” at position {pos:.1f} with {impr} impressions but weak CTR.",
            suggested_url=page or f"/blog/{_slug(q)}", target_page=page,
            internal_links_to_add=_links_text(_related_pages(pages, q, page), page),
            suggested_anchor_text=q, priority=_priority(score), score=score,
            suggested_outline=_brief(f"Intent-matched section for: {q}", q, queries_by_page.get(page, []), page),
            recommendation=(f"Why: the page ranks for “{q}” ({impr} impressions) but loses clicks. Tighten title/intro "
                            "to the query intent (and add a supporting section) to recover CTR."),
            next_action="Align the page title/intro to the query; add a supporting content section.", _key=_norm(q),
        ))

    # 3) Cannibalization — primary page + supporting article to clarify topical authority.
    cannibal: dict[str, dict[str, Any]] = {}
    for g in gsc:
        if str(g.get("opportunity_type")) != "Cannibalization" or not g.get("query"):
            continue
        c = cannibal.setdefault(_norm(g["query"]), {"q": str(g["query"]), "pages": set(), "impr": 0})
        c["pages"].add(str(g.get("page_url") or ""))
        c["impr"] += int(g.get("impressions") or 0)
    for c in cannibal.values():
        n = len([p for p in c["pages"] if p])
        score = 25 + min(c["impr"] / 20.0, 25) + 5 * max(0, n - 1)
        cands.append(_candidate(
            blog_topic=f"Consolidate topic authority: {c['q']}", target_keyword=c["q"], source="GSC",
            search_demand_evidence=f"Cannibalization — “{c['q']}” ranks across {n} pages ({c['impr']} impressions total).",
            suggested_url=f"/blog/{_slug(c['q'])}", target_page=None,
            internal_links_to_add="Pick one primary page; link the competing pages to it (or set canonical).",
            suggested_anchor_text=c["q"], priority=_priority(score), score=score,
            suggested_outline=_brief(f"Pillar/cluster plan for: {c['q']}", c["q"], [], None),
            recommendation=(f"Why: {n} pages compete for “{c['q']}”, splitting authority. Choose a primary page and "
                            "use a supporting article + internal links to consolidate."),
            next_action="Choose the primary page and add clarifying internal links.", _key=_norm(c["q"]),
        ))

    # 4) GA4 weak page — supporting content + internal links to fix intent/engagement.
    for a in ga4:
        if not a.get("weak_page_reason"):
            continue
        page = str(a.get("page_url") or "")
        sessions = int(a.get("sessions") or 0)
        er = float(a.get("engagement_rate") or 0.0)
        topic = (_path(page).strip("/").split("/")[-1] or "page").replace("-", " ") or "page"
        score = 25 + min(sessions / 5.0, 30) + max(0.0, (0.40 - er)) * 50
        cands.append(_candidate(
            blog_topic=f"Strengthen engagement for: {topic}", target_keyword=topic, source="GA4",
            search_demand_evidence=f"GA4 {a.get('weak_page_reason')} — {sessions} sessions, {er*100:.0f}% engagement on {_path(page)}.",
            suggested_url=page or f"/blog/{_slug(topic)}", target_page=page,
            internal_links_to_add=_links_text(_related_pages(pages, topic, page), page),
            suggested_anchor_text=topic, priority=_priority(score), score=score,
            suggested_outline=_brief(f"Engagement-focused support for: {topic}", topic, queries_by_page.get(page, []), page),
            recommendation=(f"Why: {_path(page)} gets traffic ({sessions} sessions) but weak engagement "
                            f"({er*100:.0f}%). A clearer intent match + supporting content and internal links can help."),
            next_action="Improve above-the-fold intent match; add supporting content + internal links.", _key=_norm("ga4:"+page),
        ))

    # 5) Audit-based — content tasks (thin content / internal linking / readability / relevance).
    for t in tasks:
        ct = str(t.get("check_type") or "")
        if ct not in CONTENT_CHECK_TYPES:
            continue
        if str(t.get("done") or "").strip().lower() in ("yes", "done", "true"):
            continue
        page = str(t.get("url") or "")
        topic = str(t.get("title") or "").strip() or (_path(page).strip("/").split("/")[-1] or "page").replace("-", " ")
        pr = str(t.get("priority") or "").strip()
        base = 45 if pr in ("High", "Critical") else 20
        score = base + 15
        cands.append(_candidate(
            blog_topic=f"Content improvement: {topic}", target_keyword=topic, source="Audit",
            search_demand_evidence=f"On-page audit: {t.get('issue') or ct} on {_path(page)} — {t.get('what_found') or ''}".strip(),
            suggested_url=page or f"/blog/{_slug(topic)}", target_page=page,
            internal_links_to_add=_links_text(_related_pages(pages, topic, page), page),
            suggested_anchor_text=topic, priority=_priority(score), score=score,
            suggested_outline=_brief(f"Content plan: {topic}", topic, queries_by_page.get(page, []), page),
            recommendation=(f"Why: the audit flagged “{t.get('issue') or ct}” ({pr or 'Medium'}). Stronger, better-linked "
                            "content addresses the issue and supports the page."),
            next_action=str(t.get("recommendation") or "Expand/strengthen the page content and internal links."),
            _key=_norm("audit:"+page+":"+ct),
        ))

    return _dedupe_and_cap(cands)


def _links_text(related: list[str], target_page: str | None) -> str:
    parts = []
    if related:
        parts.append("Link from: " + ", ".join(_path(u) for u in related))
    if target_page:
        parts.append(f"Link to: {_path(target_page)}")
    return " · ".join(parts) or "Add internal links from relevant existing pages with descriptive anchor text."


def _dedupe_and_cap(cands: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the highest-scoring candidate per dedupe key; mark cross-source overlaps as Mixed."""
    by_key: dict[str, dict[str, Any]] = {}
    for c in cands:
        k = c.get("_key") or _norm(c.get("target_keyword"))
        cur = by_key.get(k)
        if cur is None:
            by_key[k] = c
        else:
            if c.get("source") and cur.get("source") and c["source"] != cur["source"]:
                cur["source"] = "Mixed"
            if (c.get("score") or 0) > (cur.get("score") or 0):
                merged_source = "Mixed" if (c["source"] != cur.get("source") and cur.get("source")) else c.get("source")
                c["source"] = "Mixed" if cur.get("source") == "Mixed" or merged_source == "Mixed" else c["source"]
                by_key[k] = c
    ordered = sorted(by_key.values(), key=lambda c: (-(c.get("score") or 0), _norm(c.get("target_keyword"))))
    return ordered[:MAX_OPPORTUNITIES]
