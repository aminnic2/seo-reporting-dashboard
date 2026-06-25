# Off-Page / Recurring SEO — Conception (Part 2)

Transcribed from the director's conception diagram so it can be re-read any time without
the image. This is the source-of-truth flow for the Recurring SEO module.

## Flow

```
Input  ─────────────►  Schedule / Manual Recurring Run  ◄────────── (loop back if not Done)
                                  │
                                  ▼
                        Load Previous Reports
                          1. Website Health
                          2. Page Health
                          3. Keyword Tasks
                          4. Readability Tasks
                                  │
                                  ▼
                        Recheck Existing Issues ───────────►  Report: Issue Recheck
                          1. Re-run open issues
                          2. Check if fixed
                          3. Mark Fixed / Still Open
                          4. Suggest next correction
                                  │
                                  ▼
                        Search Console Query Check ────────►  Report: Search Console Queries
                          1. Queries by page
                          2. Search volume        ← NOT IMPLEMENTED (see note)
                          3. Low CTR opportunities
                          4. Keyword cannibalization
                                  │
                                  ▼
                        Google Trends Check ───────────────►  Report: Keyword Trends
                          1. Niche keyword trends
                          2. Rising keywords
                          3. Seasonal topics
                          4. Declining opportunities
                                  │
                                  ▼
                        GA4 Behavior Check ────────────────►  Report: GA4 Page Behavior
                          1. Bounce rate
                          2. Engagement rate
                          3. Weak pages
                                  │
                                  ▼
                        Blog Opportunity Check ────────────►  Report: Blog Opportunities
                          1. Blog suggestions
                          2. Internal links
                          3. Anchor text
                          4. External links
                          5. RSS feed?
                                  │
                                  ▼
                        Recurring Task List
                                  │
                                  ▼
                               Done?  ──YES──►  Final Recurring SEO Report
                                  │
                                  └──NO──► (run again later)
```

### Input fields
1. Website  2. Website Niche  3. Description  4. Competitor Suggestions
5. Keyword Suggestions  6. Search Console Property  7. GA4 Property  8. Previous SEO Setup Report

## Important deviation from the diagram — NO fake "Search volume"
The diagram lists "Search volume" under *Search Console Query Check*. **We deliberately do
NOT implement that.** Google Search Console does not provide monthly search volume. The
Search Console section reports ONLY the metrics GSC actually returns:
**Clicks · Impressions · CTR · Average Position**, plus derived opportunities (Low CTR,
Striking distance, Cannibalization). External search-demand (if ever added) would come from
a separate, clearly-labeled source — never invented.

## Build status (keep in sync)
- **Phase 0** ✅ Internal Link Evidence = incoming-only.
- **Phase 1** ✅ Skeleton: form, manual run, Load Previous Reports, Issue Recheck (compare
  baseline vs newest on-page run — decision A1), Recurring Task List, Final Report; GSC/GA4/
  Trends rendered as graceful "not configured".
- **Phase 2** ✅ Search Console Query Check — real GSC via service account (env-var creds),
  stored in `gsc_query_checks`, tasks for real opportunities only.
- **Phase 3** ✅ GA4 Behavior Check — real GA4 Data API v1beta via the existing
  `google-api-python-client` (no new deps). Landing-page dimension
  (`landingPagePlusQueryString`) with graceful fallback to `pagePath` (report labeled
  accordingly). Stored in `ga4_behavior_checks` (added `users`+`views` columns) idempotently;
  tasks only for weak pages (high traffic/views + low engagement, weak landing). Metrics:
  sessions/users/views/engagement rate/bounce rate/avg engagement time per session — no
  conversions/revenue. Creds env-only: `GA4_SERVICE_ACCOUNT_FILE` or `GA4_CREDENTIALS_JSON`.
- **Phase 4** ⏳ Google Trends Check (still stub).
- **Phase 4** ✅ Website Connections + SaaS report UX — per-website `project_integrations`
  (gsc/ga4/trends/blog; property ids/settings/status/test results only, no credentials).
  Connections cards on the project page (Connect/Test/Edit/Disconnect); recurring form drops
  manual GSC/GA4 fields and shows "Connections used for this run"; recurring runs read saved
  connections automatically. Report redesigned into tabs (Overview · Recheck · Search Console ·
  GA4 · Trends · Blog · Tasks) with Recheck collapsed (summary + first 20) and a server-side
  paginated `/recurring-runs/{id}/rechecks`.
- **Phase 4.1** ✅ Google OAuth connectors — "Connect with Google" for GSC/GA4 (web-server
  flow, `openid email`), pick a real property from the user's account, saved per website.
  Refresh tokens encrypted at rest (Fernet, `TOKEN_ENCRYPTION_KEY`) in `oauth_connections`;
  OAuth `state` signed+timed (itsdangerous). Manual entry kept as Advanced fallback;
  service account stays as fallback/admin. Adapters gained an optional `credentials=` so
  OAuth creds flow in without changing report logic. Routes: `/projects/{id}/connections/
  {gsc|ga4}/connect`, `/oauth/google/callback`, `/projects/{id}/connections/{type}/select`.
  Note: Google shows an "unverified app" warning for these sensitive scopes until the OAuth
  consent screen is verified (OK for testing, must be documented).
- **Phase 5** ✅ Blog Opportunities + report UX polish — `blog_engine.py` generates data-backed
  opportunities from stored GSC query checks + GA4 behavior + baseline audit pages/tasks +
  internal-link evidence (5 types: striking-distance, low-CTR, cannibalization, GA4 weak page,
  audit content). Deterministic scoring → High/Medium/Low, deduped, capped 30, idempotent;
  `category='Blog'` tasks for High/Medium only. Blog Opportunities tab (cards/filters/table +
  honest empty states). UX: Overview shows one "no newer audit" message + CTA (no repeated
  bullets) and dedupes next-actions; GSC Early Signals + GA4 Other Pages capped at 20 with
  Show all/Collapse; GSC/GA4 source badge ("Connected via Google OAuth" vs "Service account /
  manual fallback", from `recurring_runs.settings_json` metadata). **Google Trends intentionally
  excluded** — Trends tab is a "Later phase" placeholder.
- **Phase 6** ⏳ Scheduling + live re-crawl recheck.
