# n8n Payload Contract

Backend base URL (production): **`https://your-dashboard-host.example.com`**
(configurable via the `DASHBOARD_BASE_URL` env var on the host).

n8n should send one POST request to:

```text
POST https://your-dashboard-host.example.com/ingest
```

> Note: Workflow 1 currently uses the full-site crawler endpoint
> `POST https://your-dashboard-host.example.com/crawl` (Python crawls the whole site in the
> background). `/ingest` remains available for sending pre-crawled evidence.

## Required shape

```json
{
  "project": {
    "name": "example-shop.ch",
    "domain": "https://example-shop.ch",
    "website_niche": "jewelry",
    "target_market": "Switzerland",
    "target_language": "German",
    "description": "Swiss jewelry brand selling necklaces, bracelets, rings and earrings.",
    "concept": "Online jewelry store",
    "website_type": "E-com",
    "competitor_suggestions": ["christ-swiss.ch", "thomassabo.com"],
    "keyword_suggestions": ["schmuck schweiz", "gold ringe"]
  },
  "run": {
    "run_id": "20260605120000",
    "started_at": "2026-06-05T12:00:00Z",
    "completed_at": "2026-06-05T12:05:00Z",
    "crawl_limit": 3,
    "max_iterations": 1,
    "phases_completed": ["web_health", "page_health", "keyword", "readability"]
  },
  "site_health": {},
  "keyword_data": [],
  "pages": []
}
```

## Overall Website Health evidence

Send the Phase 1 Website Health result once per run. Python will render the exact director checks:

```json
{
  "site_health": {
    "sitemap_found": true,
    "sitemap_status": "Found",
    "sitemap_type": "sitemapindex",
    "sitemap_url": "https://example-shop.ch/sitemap_index.xml",
    "urls_found": 109,
    "crawled_pages": 5,
    "indexable_pages": 5,
    "noindex_pages": 0,
    "redirects_count": 0,
    "broken_pages_count": 0,
    "affected_urls": [],
    "pagespeed_status": "available",
    "lcp_seconds": 2.4,
    "tbt_ms": 180,
    "cls": 0.02,
    "performance_score": 91,
    "robots_txt_exists": true,
    "robots_summary": "robots.txt blocks technical/admin/cart-action URLs and exposes the sitemap.",
    "robots_recommendation": "Keep technical URLs blocked and public SEO pages crawlable.",
    "server_behavior_summary": "Direct .htaccess access is not available remotely. Server behavior is inferred from HTTP status and redirect responses.",
    "server_behavior_recommendation": "Review redirects only if unexpected redirects or broken responses appear.",
    "proper_404_status_code": 404,
    "proper_404_url": "https://example-shop.ch/seo-test-404"
  }
}
```

If PageSpeed is not available, send:

```json
{
  "pagespeed_status": "skipped_no_key",
  "lcp_seconds": null,
  "tbt_ms": null,
  "cls": null,
  "performance_score": null
}
```

## Page evidence fields

Each page should include as much raw evidence as possible:

```json
{
  "url": "https://example.com/page/",
  "page_type": "Content Page",
  "crawl_status": "crawled",
  "http_status": 200,
  "is_indexable": true,
  "title": "Page title",
  "meta_description": "Meta description",
  "h1": "Main heading",
  "visible_text": "Full clean visible text from the page, not only a snippet",
  "raw_html": "<html>...</html>",
  "is_redirect": false,
  "is_broken": false,
  "redirect_target": null,
  "pagespeed_status": "available",
  "lcp_seconds": 2.4,
  "tbt_ms": 180,
  "cls": 0.02,
  "performance_score": 91,
  "internal_links": [
    {
      "target_url": "https://example.com/target/",
      "anchor_text": "Anchor text",
      "is_internal": true
    }
  ],
  "images": [
    {
      "src": "image.jpg",
      "alt": "Image alt text",
      "title": "Image title"
    }
  ]
}
```

Important: `visible_text` must be the full visible page text. If n8n sends only a short excerpt, Python will still calculate safely, but keyword density and readability will say the evidence is too small. The dashboard cannot calculate real density from 16 words if the real page has hundreds of words.

## Keyword data

Keyword rows should be sent as JSON rows from the uploaded keyword file.

```json
{
  "keyword": "gold ringe",
  "country": "Switzerland",
  "language": "German",
  "monthly_search_volume": 1300,
  "competition": "Medium",
  "category_target": "Rings / Gold",
  "source": "uploaded_file"
}
```

Do not send fake volume. If volume is missing, omit it or set it to null.

## Why this contract matters

n8n should no longer calculate final keyword density, readability, image checks, or comparison logic. It should send evidence. Python calculates the final report values.
