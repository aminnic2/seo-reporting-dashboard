"""Full-site crawler for the SEO dashboard.

n8n is great for collecting form input + the keyword file, but it cannot hold a
whole site in one execution. This module lets the Python backend crawl an entire
site in small bounded batches (no memory blow-up) and produce the SAME per-page
evidence shape the dashboard already ingests, so the report is identical at scale.

Public entry point: ``crawl_site(website, max_pages, concurrency)`` -> (pages, site_meta).
Each page dict matches ``PageIn`` fields in app.py.
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

try:
    from bs4 import BeautifulSoup
except Exception:  # pragma: no cover - bs4 is a hard dependency in production
    BeautifulSoup = None

UA = "Mozilla/5.0 (compatible; SEO-Dashboard-Crawler/1.0)"
HEADERS = {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,application/xml"}


# --------------------------------------------------------------------------- #
# URL discovery (robots.txt + sitemap / sitemap index)
# --------------------------------------------------------------------------- #
def _decode_xml(value: str) -> str:
    return (
        str(value or "")
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&apos;", "'")
        .strip()
    )


def _locs(xml: str) -> list[str]:
    return [
        _decode_xml(m)
        for m in re.findall(r"<\s*loc\s*>\s*([^<]+?)\s*<\s*/\s*loc\s*>", xml or "", re.I)
        if re.match(r"^https?://", _decode_xml(m), re.I)
    ]


def _is_xml_url(url: str) -> bool:
    return bool(re.search(r"\.xml(\.gz)?(\?|$)", url, re.I))


def _normalize_page_url(url: str) -> str:
    url = (url or "").split("#")[0].strip()
    if not re.match(r"^https?://", url, re.I):
        return ""
    if _is_xml_url(url):
        return ""
    return url


async def _get(client: httpx.AsyncClient, url: str, *, follow: bool = True) -> httpx.Response | None:
    try:
        return await client.get(url, follow_redirects=follow)
    except Exception:
        return None


async def discover_urls(client: httpx.AsyncClient, website: str) -> tuple[list[str], dict[str, Any]]:
    """Find page URLs via sitemap.xml / sitemap_index.xml / robots.txt Sitemap directive."""
    website = website.rstrip("/")
    meta: dict[str, Any] = {
        "sitemap_found": False,
        "sitemap_status": "missing",
        "sitemap_type": None,
        "sitemap_url": None,
        "robots_txt_exists": None,
        "child_sitemaps": 0,
    }

    # robots.txt -> Sitemap: directives + existence
    robots = await _get(client, website + "/robots.txt")
    directives: list[str] = []
    if robots is not None:
        meta["robots_txt_exists"] = 200 <= robots.status_code < 400
        if meta["robots_txt_exists"]:
            directives = [
                m.strip()
                for m in re.findall(r"^\s*Sitemap:\s*(\S+)\s*$", robots.text, re.I | re.M)
            ]

    # Candidate sitemap locations, in priority order.
    candidates = [website + "/sitemap.xml", website + "/sitemap_index.xml", *directives]
    seen_sitemaps: set[str] = set()
    page_urls: list[str] = []
    seen_pages: set[str] = set()

    async def collect_from_sitemap(url: str, depth: int = 0) -> None:
        if url in seen_sitemaps or depth > 3:
            return
        seen_sitemaps.add(url)
        resp = await _get(client, url)
        if resp is None or not (200 <= resp.status_code < 400):
            return
        body = resp.text
        is_index = bool(re.search(r"<\s*sitemapindex(\s|>|\sxmlns)", body, re.I))
        is_urlset = bool(re.search(r"<\s*urlset(\s|>|\sxmlns)", body, re.I))
        if not (is_index or is_urlset) and "<loc" not in body.lower():
            return
        if not meta["sitemap_found"]:
            meta.update(
                sitemap_found=True,
                sitemap_status="found",
                sitemap_url=url,
                sitemap_type="sitemapindex" if is_index else "urlset",
            )
        for loc in _locs(body):
            if _is_xml_url(loc) or (is_index and re.search(r"sitemap", loc, re.I)):
                meta["child_sitemaps"] += 1
                await collect_from_sitemap(loc, depth + 1)
            else:
                norm = _normalize_page_url(loc)
                key = norm.lower().rstrip("/")
                if norm and key not in seen_pages:
                    seen_pages.add(key)
                    page_urls.append(norm)

    for cand in candidates:
        await collect_from_sitemap(cand)
        if page_urls:
            break

    meta["urls_found"] = len(page_urls)
    return page_urls, meta


# --------------------------------------------------------------------------- #
# Per-page extraction (mirrors the n8n "Analyze Crawled Pages" evidence)
# --------------------------------------------------------------------------- #
def _first(html: str, pattern: str) -> str:
    m = re.search(pattern, html or "", re.I | re.S)
    return (m.group(1) or "").strip() if m else ""


def _strip_tags(html: str) -> str:
    text = re.sub(r"<(script|style|noscript|svg)[\s\S]*?</\1>", " ", html or "", flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = (
        text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    )
    return re.sub(r"\s+", " ", text).strip()


# --- boilerplate detection (real HTML parser; reliable on page-builder markup) -
# A link is excluded from internal-link analysis if any ANCESTOR is a header/nav/
# footer region, has a navigation/banner/contentinfo role, or carries a nav/menu/
# cookie/sidebar class. We deliberately do NOT match generic words like "widget"
# or "content" — page builders (Elementor, etc.) wrap real content in those.
_BP_TAGS = {"header", "nav", "footer"}
_BP_ROLES = {"navigation", "banner", "contentinfo", "menu", "menubar"}
_BP_WORDS = {
    "nav", "navbar", "navigation", "menu", "megamenu", "submenu", "breadcrumb", "breadcrumbs",
    "cookie", "cookies", "consent", "offcanvas", "sidebar", "masthead", "colophon", "topbar", "pagination",
}


def _node_words(node: Any) -> set[str]:
    """Lowercased word-parts of a node's class + id (split on -, _, space)."""
    out: set[str] = set()
    items = list(node.get("class") or [])
    if node.get("id"):
        items.append(node.get("id"))
    for value in items:
        for part in re.split(r"[-_ ]", str(value).lower()):
            if part:
                out.add(part)
    return out


def _is_boilerplate_link(a: Any) -> bool:
    """True if the <a> sits inside header/footer/nav/menu/sidebar/cookie boilerplate."""
    for parent in a.parents:
        if parent is None or parent.name is None:
            continue
        if parent.name in _BP_TAGS:
            return True
        if str(parent.get("role") or "").lower() in _BP_ROLES:
            return True
        if _node_words(parent) & _BP_WORDS:
            return True
    return False


def _node_context(a: Any) -> str | None:
    """Nearby visible text for a link: the text of its containing block."""
    block = a.find_parent(["p", "li", "td", "h1", "h2", "h3", "h4", "figcaption", "blockquote", "dd"])
    if block is None:
        block = a.parent
    if block is None:
        return None
    text = re.sub(r"\s+", " ", block.get_text(" ", strip=True))
    return text[:220] or None


def mark_sitewide_links(pages: list[dict[str, Any]], threshold: float = 0.6) -> None:
    """Demote links that repeat on most pages (template/footer menus built without
    semantic tags): a same target+anchor combo on >= threshold of pages is boilerplate."""
    total = len(pages)
    if total < 5:
        return
    seen_on: dict[tuple[str, str], int] = {}
    for pg in pages:
        keys = {
            (str(l.get("target_url") or "").split("#")[0].rstrip("/").lower(), str(l.get("anchor_text") or "").strip().lower())
            for l in (pg.get("internal_links") or [])
            if l.get("is_internal", True) and l.get("in_content", True)
        }
        for k in keys:
            seen_on[k] = seen_on.get(k, 0) + 1
    sitewide = {k for k, n in seen_on.items() if n / total >= threshold}
    if not sitewide:
        return
    for pg in pages:
        for l in (pg.get("internal_links") or []):
            key = (str(l.get("target_url") or "").split("#")[0].rstrip("/").lower(), str(l.get("anchor_text") or "").strip().lower())
            if l.get("in_content", True) and key in sitewide:
                l["in_content"] = False


def extract_page(url: str, status: int, headers: dict[str, str], body: str) -> dict[str, Any]:
    hl = {k.lower(): v for k, v in (headers or {}).items()}
    if status >= 500:
        category = "5xx"
    elif status >= 400:
        category = "4xx"
    elif status >= 300:
        category = "redirect"
    elif status >= 200:
        category = "ok"
    else:
        category = "unknown"

    content_type = str(hl.get("content-type", "")).lower()
    is_html = "html" in content_type or bool(re.search(r"<html|<title|<body", body or "", re.I))
    robots_meta = _first(body, r'<meta[^>]+name=["\']robots["\'][^>]+content=["\']([^"\']+)["\']').lower()
    x_robots = str(hl.get("x-robots-tag", "")).lower()
    noindex = "noindex" in robots_meta or "noindex" in x_robots

    title = _strip_tags(_first(body, r"<title[^>]*>([\s\S]*?)</title>"))
    meta_desc = _first(body, r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([\s\S]*?)["\']')
    h1_values = [_strip_tags(h) for h in re.findall(r"<h1[^>]*>([\s\S]*?)</h1>", body or "", re.I)]
    h1_values = [h for h in h1_values if h]

    # internal links — parse the DOM and flag whether each link sits in real content
    # (vs header/footer/nav/menu/cookie boilerplate), capturing nearby text for evidence.
    host = urlparse(url).hostname or ""
    links: list[dict[str, Any]] = []
    soup = None
    if BeautifulSoup is not None and body:
        try:
            soup = BeautifulSoup(body, "html.parser")
        except Exception:
            soup = None
    if soup is not None:
        for a in soup.find_all("a", href=True):
            href = str(a.get("href") or "").split("#")[0].strip()
            if not href or href.lower().startswith(("javascript:", "mailto:", "tel:", "data:")):
                continue
            try:
                absu = urljoin(url, href)
            except Exception:
                absu = href
            anchor = re.sub(r"\s+", " ", a.get_text(" ", strip=True))[:200]
            try:
                internal = (urlparse(absu).hostname or "") == host
            except Exception:
                internal = True
            in_content = not _is_boilerplate_link(a)
            links.append({
                "target_url": absu,
                "anchor_text": anchor,
                "is_internal": internal,
                "in_content": in_content,
                "anchor_context": _node_context(a) if in_content else None,
            })
            if len(links) >= 600:
                break

    # images
    images: list[dict[str, Any]] = []
    for tag in re.findall(r"<img\b[^>]*>", body or "", re.I):
        src_m = re.search(r'\ssrc\s*=\s*("|\')([^"\']*)\1', tag, re.I)
        alt_m = re.search(r'\salt\s*=\s*("|\')([^"\']*)\1', tag, re.I)
        title_m = re.search(r'\stitle\s*=\s*("|\')([^"\']*)\1', tag, re.I)
        srcv = ""
        if src_m:
            try:
                srcv = urljoin(url, src_m.group(2))
            except Exception:
                srcv = src_m.group(2)
        images.append(
            {"src": srcv, "alt": alt_m.group(2) if alt_m else None, "title": title_m.group(2) if title_m else None}
        )
        if len(images) >= 500:
            break

    visible_text = _strip_tags(body)
    return {
        "url": url,
        "page_type": None,
        "crawl_status": category,
        "http_status": status or None,
        "is_indexable": category == "ok" and not noindex,
        "is_redirect": category == "redirect",
        "is_broken": status >= 400,
        "redirect_target": hl.get("location") or None,
        "title": title or None,
        "meta_description": meta_desc or None,
        "h1": (h1_values[0] if h1_values else None),
        "visible_text": visible_text,
        "raw_html": body or "",
        "pagespeed_status": "skipped_no_key",
        "lcp_seconds": None,
        "tbt_ms": None,
        "cls": None,
        "performance_score": None,
        "internal_links": links,
        "images": images,
    }


# --------------------------------------------------------------------------- #
# Sampled PageSpeed (Core Web Vitals) — running PSI on every page is too slow /
# quota-heavy, so we sample a few representative pages and use their average.
# --------------------------------------------------------------------------- #
def _psi_metrics(data: dict[str, Any]) -> dict[str, Any] | None:
    lr = (data or {}).get("lighthouseResult") or {}
    audits = lr.get("audits") or {}
    if not audits:
        return None

    def num(audit_id: str) -> float | None:
        v = (audits.get(audit_id) or {}).get("numericValue")
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    perf = ((lr.get("categories") or {}).get("performance") or {}).get("score")
    lcp = num("largest-contentful-paint")
    return {
        "lcp_seconds": round(lcp / 1000, 3) if lcp is not None else None,
        "tbt_ms": num("total-blocking-time"),
        "cls": num("cumulative-layout-shift"),
        "performance_score": round(float(perf) * 100, 1) if perf is not None else None,
    }


async def sample_pagespeed(
    pages: list[dict[str, Any]], api_key: str, sample: int = 5, concurrency: int = 5, timeout: float = 90.0
) -> dict[str, Any]:
    """Run PageSpeed (mobile) on indexable HTML pages, attach per-page metrics, and
    return the site-level averages. ``sample <= 0`` means EVERY eligible page."""
    import asyncio

    if not api_key:
        return {}
    # Prefer the homepage, then other indexable 200 pages.
    eligible = [p for p in pages if p.get("crawl_status") == "ok" and p.get("is_indexable")]
    eligible.sort(key=lambda p: (urlparse(p["url"]).path not in ("", "/"), len(p["url"])))
    chosen = eligible if sample <= 0 else eligible[: sample]
    if not chosen:
        return {}

    sem = asyncio.Semaphore(max(1, concurrency))
    collected: list[dict[str, Any]] = []

    async with httpx.AsyncClient(timeout=timeout) as client:
        async def run_one(page: dict[str, Any]) -> None:
            metrics = None
            for attempt in range(3):  # retry transient errors / rate limits
                try:
                    async with sem:
                        r = await client.get(
                            "https://www.googleapis.com/pagespeedonline/v5/runPagespeed",
                            params={"url": page["url"], "strategy": "mobile", "key": api_key},
                        )
                    if r.status_code == 200:
                        metrics = _psi_metrics(r.json())
                        if metrics:
                            break
                    elif r.status_code not in (429, 500, 502, 503):
                        break  # permanent error for this URL
                except Exception:
                    pass
                await asyncio.sleep(2 * (attempt + 1))
            if metrics:
                page.update(metrics)
                page["pagespeed_status"] = "available"
                collected.append(metrics)

        await asyncio.gather(*(run_one(p) for p in chosen))

    if not collected:
        return {}

    def avg(field: str) -> float | None:
        vals = [m[field] for m in collected if m.get(field) is not None]
        return round(sum(vals) / len(vals), 3) if vals else None

    return {
        "pagespeed_status": "available",
        "lcp_seconds": avg("lcp_seconds"),
        "tbt_ms": avg("tbt_ms"),
        "cls": avg("cls"),
        "performance_score": avg("performance_score"),
        "pagespeed_sampled": len(collected),
    }


async def probe_404(client: httpx.AsyncClient, website: str) -> dict[str, Any]:
    """Request a URL that should not exist and judge how the site handles missing pages."""
    import time as _t

    fake_url = website.rstrip("/") + f"/__seo-test-404-{int(_t.time())}"
    result: dict[str, Any] = {
        "proper_404_url": fake_url,
        "proper_404_status_code": None,
        "fake_404_final_url": None,
        "proper_404_status": "Skipped / Not Available",
        "proper_404_detail": "404 handling could not be checked.",
        "proper_404_recommendation": "Ensure missing pages return HTTP 404 or 410.",
    }
    try:
        resp = await client.get(fake_url, follow_redirects=True)
    except Exception:
        return result
    code = resp.status_code
    final = str(resp.url)
    home = website.rstrip("/") + "/"
    result["proper_404_status_code"] = code
    result["fake_404_final_url"] = final
    redirected_home = final.rstrip("/") in (website.rstrip("/"), home.rstrip("/"))
    if code in (404, 410):
        result.update(
            proper_404_status="Healthy",
            proper_404_detail=f"Test URL returned HTTP {code}, so missing pages are handled correctly.",
            proper_404_recommendation="No action needed — missing pages return a proper 404/410.",
        )
    elif code == 200 and redirected_home:
        result.update(
            proper_404_status="Needs Work",
            proper_404_detail="Test URL redirected to the homepage instead of returning 404.",
            proper_404_recommendation="Return HTTP 404 for missing pages instead of redirecting to the homepage.",
        )
    elif code == 200:
        result.update(
            proper_404_status="Needs Work",
            proper_404_detail="Test URL returned HTTP 200. This may be a soft 404 and should be fixed.",
            proper_404_recommendation="Configure missing pages to return HTTP 404 (or 410) instead of 200.",
        )
    elif code >= 500:
        result.update(
            proper_404_status="Critical",
            proper_404_detail=f"Test URL returned a server error (HTTP {code}) instead of a clean 404.",
            proper_404_recommendation="Fix the server so missing pages return HTTP 404, not a 5xx error.",
        )
    elif 300 <= code < 400:
        result.update(
            proper_404_status="Needs Work",
            proper_404_detail=f"Test URL returned HTTP {code} (redirect) instead of a 404.",
            proper_404_recommendation="Return HTTP 404 for missing pages instead of redirecting.",
        )
    else:
        result.update(
            proper_404_status="Needs Work",
            proper_404_detail=f"Test URL returned HTTP {code} instead of a clean 404.",
            proper_404_recommendation="Return HTTP 404 (or 410) for missing pages.",
        )
    return result


# --------------------------------------------------------------------------- #
# Crawl orchestration (bounded concurrency, bounded memory)
# --------------------------------------------------------------------------- #
async def crawl_site(
    website: str,
    max_pages: int = 200,
    concurrency: int = 8,
    timeout: float = 30.0,
    pagespeed_api_key: str = "",
    pagespeed_sample: int = 5,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    import asyncio

    website = (website or "").rstrip("/")
    if not re.match(r"^https?://", website, re.I):
        website = "https://" + website

    limits = httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency)
    async with httpx.AsyncClient(
        headers=HEADERS, timeout=timeout, limits=limits, follow_redirects=False
    ) as client:
        urls, meta = await discover_urls(client, website)
        urls = urls[: max(1, max_pages)]

        sem = asyncio.Semaphore(concurrency)
        pages: list[dict[str, Any]] = []

        async def fetch_one(u: str) -> None:
            async with sem:
                resp = await _get(client, u, follow=False)
            if resp is None:
                pages.append(
                    {
                        "url": u,
                        "crawl_status": "error",
                        "http_status": None,
                        "is_indexable": False,
                        "is_broken": True,
                        "raw_html": "",
                        "visible_text": "",
                        "internal_links": [],
                        "images": [],
                        "pagespeed_status": "skipped_no_key",
                    }
                )
                return
            pages.append(extract_page(u, resp.status_code, dict(resp.headers), resp.text))

        await asyncio.gather(*(fetch_one(u) for u in urls))

        # Backend-side Proper 404 check (request a URL that should not exist).
        four04 = await probe_404(client, website)

    # Demote template links that repeat across most pages (non-semantic menus/footers).
    mark_sitewide_links(pages)

    # Optional: sampled PageSpeed (Core Web Vitals) on a few representative pages.
    psi_site = await sample_pagespeed(pages, pagespeed_api_key, sample=pagespeed_sample)

    # site-level rollup
    indexable = [p for p in pages if p.get("is_indexable")]
    noindex = [p for p in pages if p.get("crawl_status") == "ok" and not p.get("is_indexable")]
    redirects = [p for p in pages if p.get("is_redirect")]
    broken = [p for p in pages if p.get("is_broken")]
    site_meta = {
        "sitemap_found": meta.get("sitemap_found"),
        "sitemap_status": "Found" if meta.get("sitemap_found") else "Not found",
        "sitemap_type": meta.get("sitemap_type"),
        "sitemap_url": meta.get("sitemap_url"),
        "urls_found": meta.get("urls_found"),
        "crawled_pages": len(pages),
        "indexable_pages": len(indexable),
        "noindex_pages": len(noindex),
        "redirects_count": len(redirects),
        "broken_pages_count": len(broken),
        "affected_urls": [p["url"] for p in (broken + redirects)][:25],
        "pagespeed_status": psi_site.get("pagespeed_status", "skipped_no_key"),
        "lcp_seconds": psi_site.get("lcp_seconds"),
        "tbt_ms": psi_site.get("tbt_ms"),
        "cls": psi_site.get("cls"),
        "performance_score": psi_site.get("performance_score"),
        "robots_txt_exists": meta.get("robots_txt_exists"),
        "robots_summary": "robots.txt is reachable." if meta.get("robots_txt_exists") else "robots.txt was not reachable.",
        "proper_404_url": four04.get("proper_404_url"),
        "proper_404_status_code": four04.get("proper_404_status_code"),
        "proper_404_final_url": four04.get("fake_404_final_url"),
        "proper_404_status": four04.get("proper_404_status"),
        "proper_404_detail": four04.get("proper_404_detail"),
        "proper_404_recommendation": four04.get("proper_404_recommendation"),
    }
    return pages, site_meta
