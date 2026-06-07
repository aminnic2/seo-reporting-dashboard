# SEO Dashboard

This is the local backend/dashboard for Workflow 1.

The goal is to stop creating many Google Sheet detail tabs. n8n will stay the crawler/orchestrator, then send normalized page evidence to this backend.

Python stores the evidence in SQLite and calculates the report sections:

- Overall Website Health
- Each Page Health
- Keyword Check
- Readability
- Task board

The important rule: n8n sends evidence, Python calculates the final report values. For keyword density and readability, n8n must send full `visible_text`, not a short snippet.

## Run locally

```powershell
pip install -r requirements.txt
uvicorn seo_dashboard.app:app --reload --port 8000
```

Health check:

```text
http://127.0.0.1:8000/healthz
```

Dashboard:

```text
http://127.0.0.1:8000/
```

## Routes

- `POST /ingest`
- `GET /`
- `GET /runs/{run_id}`
- `GET /pages/{page_id}`
- `GET /runs/{run_id}/tasks`

## n8n integration

Add one HTTP Request node near the end of Workflow 1 that posts the normalized JSON payload to `/ingest`.

See `N8N_PAYLOAD_CONTRACT.md` for the full payload shape, including `site_health`, page PageSpeed metrics, keyword data, links, images, raw HTML, and full visible text.
