# SEO Reporting & Automation Dashboard

**Sanitized portfolio version of an internship engineering project.**

A production-oriented SEO automation and reporting platform: it crawls a website,
runs deterministic technical checks, stores every finding in a relational
database, and turns the result into page-health scores, prioritised tasks and
exportable reports. Search Console and GA4 data are layered on top as read-only
reporting.

This public repository is a **sanitized** version. Client identifiers, internal
infrastructure and credentials have been removed; all examples use fictional
domains.

---

## Overview

The system grew in three stages, and the current architecture reflects that:

**1 · n8n automation prototype** — the original pipeline ran entirely as an n8n
workflow: crawl, check, write to spreadsheets. Fast to build, but the reporting
logic was spread across workflow nodes and the output was flat.

**2 · Python/FastAPI backend** — the checking and scoring logic moved into a
Python service with a documented JSON ingest contract. The automation layer
became responsible for *collecting evidence*; the backend became responsible for
*calculating conclusions*.

**3 · Database-backed dashboard** — a relational schema underneath meant findings
persisted across runs, which unlocked what flat exports could not do:
run-over-run comparison, issue re-checks, and recurring scheduled reporting.

---

## What it does

**Crawling and extraction**
- Sitemap and `robots.txt` discovery with fallback crawling
- HTTP status and indexability checks, redirect-aware
- Page content and HTML extraction

**Deterministic on-page checks**
- Titles, meta descriptions, H1 and heading structure, canonical tags
- Structured data detection
- Images and ALT attribute coverage
- Internal linking, including boilerplate/site-wide link detection
- Readability scoring and text-to-HTML ratio
- Keyword targeting and phrase-aware focus-keyword analysis

**Reporting**
- Prioritised SEO task lists with severity and verification flags
- Page-health and site-health scoring
- Run-over-run comparison — what was fixed, what is still open
- Recurring scheduled reporting with issue re-check cycles
- CSV and PDF export

**Google integrations (read-only)**
- Search Console: query performance, striking-distance opportunities, low-CTR
  pages, keyword cannibalisation detection
- Google Analytics 4: page behaviour, engagement and weak-page analysis

---

## Engineering principles

**Deterministic checks first.** Every technical finding comes from an explicit
rule with a defined threshold. Nothing about a page's technical state is inferred
by a model.

**Explicit `skipped` and `unavailable` states.** A check that could not run is
never reported as passing. When an external API is unavailable or a key is
missing, the result says so rather than defaulting to clean — a silently failing
check is worse than one that reports nothing.

**Language-model output grounded in confirmed findings.** Where a model is used
in the automation layer, it is limited to phrasing — readability summaries and
action-plan wording — and constrained to the list of issues the deterministic
checks already confirmed. It cannot introduce a finding.

**No invented metrics.** Search Console does not expose monthly search volume, so
this system does not report it. Only metrics the APIs actually return are shown:
clicks, impressions, CTR, average position, and derived opportunities computed
from them.

**Read-only Google access.** The integrations request reporting scopes only. The
platform never writes to a connected Google account.

---

## High-level architecture

Audit pipeline:

```mermaid
flowchart LR
    A[Website] --> B[Crawl / Extraction]
    B --> C[Deterministic SEO Checks]
    C --> D[(Database)]
    D --> E[FastAPI]
    E --> F[Dashboard / Reports]
```

Reporting integrations:

```mermaid
flowchart LR
    G[Search Console + GA4] --> H[OAuth2]
    H --> I[Analysis / Opportunities]
    I --> J[Dashboard]
```

---

## Technology

| Layer | Stack |
|---|---|
| Backend | Python, FastAPI |
| Data | SQLite (operating database), PostgreSQL migration path |
| Automation | n8n |
| Integrations | REST APIs, OAuth2, Google Search Console API, Google Analytics 4 |
| Parsing | BeautifulSoup, httpx |
| Deployment | Docker, Docker Compose |
| Tooling | Git / GitHub |

---

## Screenshots

*Sanitized screenshots to be added.*

Any screenshot published here must show only fictional demo data — no client
names, domains, URLs, account identifiers, email addresses or live metrics.

---

## Public demo data

Every domain, hostname and identifier in this repository is fictional
(`example-shop.ch`, `your-dashboard-host.example.com`). Sample values are
representative in shape and range so the report formats are readable, but they do
not correspond to any real site. **No synthetic data is presented as real audit
output**, and no real audit database is included.

---

## Repository structure

```
seo_dashboard/
  app.py                  FastAPI application: routes, ingest, report rendering
  crawler.py              Page fetching, HTML extraction, internal-link analysis
  calculations.py         Scoring, keyword analysis, health computation
  db.py                   Relational schema and queries
  auth.py                 Password hashing and server-side sessions
  google_oauth.py         OAuth2 flow; refresh tokens encrypted at rest
  connections.py          Per-project integration configuration
  recurring.py            Recurring runs, re-checks, scheduled reporting
  blog_engine.py          Content opportunity analysis
  pdf.py                  PDF export
  integrations/
    search_console_service.py
    ga4_service.py
    trends_service.py
scripts/
  migrate_sqlite_to_postgres.py
  db_selfcheck.py
docs/                     Deployment options and module conception notes
docker-compose.yml        Local / self-hosted deployment
env.example               Environment variable names (no values)
```

---

## Running locally

```bash
git clone <this-repo>
cd seo-reporting-dashboard

python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp env.example .env              # then fill in your own values
uvicorn seo_dashboard.app:app --reload
```

Open `http://localhost:8000`. An admin user is created on first start from the
`ADMIN_EMAIL` / `ADMIN_PASSWORD` values in your `.env`.

Or with Docker:

```bash
cp env.example .env
docker compose up --build
```

**No credentials are required to run a crawl and read reports.** The Google
integrations are optional and stay disabled until you supply your own credentials
— the app reports "connector not configured" rather than failing. `env.example`
documents every variable name; it contains no values.

---

## Limitations

Stated plainly, because a portfolio repository should be honest about its edges:

- **This public repository is sanitized.** Client identifiers, internal
  infrastructure, production endpoints and credentials have been removed.
- **The internal production n8n workflow is not included.** It is employer-owned
  and remains private.
- **The published workflow export is a sanitized predecessor** — a development
  version of the automation, not the operational one.
- **SQLite is the operating database.** A PostgreSQL migration script exists and
  the schema is designed to translate, but PostgreSQL has not been the running
  database.
- **Google Ads API is not implemented.** No advertising or cost data flows
  through this system.
- **No fabricated search volume.** Search Console does not provide it, so it is
  not reported or estimated.
- **Google connections require your own credentials** — an OAuth client, or
  service-account keys, from your own Google Cloud project.
- Some functionality assumes the companion n8n automation layer for scheduled
  collection.

---

## Security & confidentiality

- All secrets are read from environment variables. Nothing is hardcoded.
- `.env`, databases, logs and credential files are git-ignored.
- Passwords are hashed with PBKDF2-SHA256; sessions are server-side.
- OAuth refresh tokens are encrypted at rest with Fernet.
- Google integrations request read-only reporting scopes.
- Client identifiers, credentials, production endpoints and internal
  infrastructure references have been intentionally removed from this repository,
  including from its commit history.

---

## Status

**Sanitized portfolio version of an internship engineering project.**

Built during an AI Automation & Software Systems internship in Switzerland. It is
published to show engineering approach and structure, not as a maintained
product or a hosted service.
