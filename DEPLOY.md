# Deploy the SEO Dashboard (permanent, password-protected link)

Goal: a stable URL that works 24/7 (even when your laptop is off) and asks the
director for a password.

## 🚀 SaaS v2 deploy (login + Postgres + in-dashboard audits) — recommended

The app is now a small multi-website SaaS: **email/password login**, a **Websites
home**, **per-website audit history**, and a **New Audit** form that crawls a site
from inside the dashboard (n8n is now optional). It runs on **Postgres** in
production via `DATABASE_URL` (SQLite is still the default for local dev).

Deploy with **docker-compose** (app + Postgres):

```bash
cp env.example .env          # then edit: POSTGRES_PASSWORD, ADMIN_EMAIL/PASSWORD, etc.
docker compose up -d --build

# (first time only) bring the existing SQLite runs into Postgres:
#   put the old seo_dashboard.sqlite3 in ./data/ first, then:
docker compose run --rm app python scripts/migrate_sqlite_to_postgres.py

# confirm the database is wired correctly:
docker compose run --rm app python scripts/db_selfcheck.py
```

Then point **Nginx → `127.0.0.1:8000`** with HTTPS for `your-dashboard-host.example.com` (as today).

**New / changed environment variables** (see `env.example`):

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | Postgres URL in production. **Unset = SQLite** (unchanged dev behaviour). |
| `POSTGRES_DB/USER/PASSWORD` | Used by docker-compose to create Postgres + build `DATABASE_URL`. |
| `ADMIN_EMAIL` / `ADMIN_PASSWORD` | First admin user, auto-created on first start (falls back to `DASHBOARD_USER`/`DASHBOARD_PASSWORD`). |
| `COOKIE_SECURE` | `true` in production (HTTPS) so the session cookie is Secure. |
| `PAGESPEED_API_KEY` | Optional; used when "Run PageSpeed" is ticked on the audit form. |

> The `/crawl` and `/ingest` API stay open for n8n; everything else now requires login.
> If you deploy **without** `DATABASE_URL`, it still works on SQLite and seeds the admin
> from `DASHBOARD_PASSWORD` — but use Postgres for the real SaaS.

---

## ✅ Production (live)

The dashboard is **live and company-hosted**:

- **URL:** https://your-dashboard-host.example.com/
- **Login:** user `director` + the password set on the host (configured by the
  host/admin — not stored in this repo).
- Runs on the company server with **Docker** (set up by Hajar.Dev).

Share with the director:
- **Link:** https://your-dashboard-host.example.com/ (or a specific run, e.g. `https://your-dashboard-host.example.com/runs/17`)
- **Username:** `director` · **Password:** the configured one.

### Environment variables on the host
See `env.example`. The important ones:

| Variable | Purpose |
|---|---|
| `DASHBOARD_BASE_URL` | Public URL for share/redirect links, e.g. `https://your-dashboard-host.example.com` |
| `DASHBOARD_USER` / `DASHBOARD_PASSWORD` | Basic Auth on the viewer pages (the `/crawl`, `/ingest`, `/healthz` API stays open for n8n) |
| `SEO_DASHBOARD_DB` | SQLite path on a **persistent** volume so data survives redeploys |

### Point n8n at production
In Workflow 1, the crawl node posts to:
- **Start Full-Site Crawl** → `https://your-dashboard-host.example.com/crawl`

### How to redeploy
1. Push code to the connected GitHub branch (`main`).
2. On the server, pull the latest and rebuild the container (Hajar.Dev / host admin):
   ```bash
   git pull
   docker build -t seo-dashboard .
   docker rm -f seo-dashboard
   docker run -d --restart unless-stopped -p 127.0.0.1:8000:8000 \
     -v /opt/seo-data:/data \
     -e DASHBOARD_BASE_URL=https://your-dashboard-host.example.com \
     -e SEO_DASHBOARD_DB=/data/seo_dashboard.sqlite3 \
     -e DASHBOARD_USER=director -e DASHBOARD_PASSWORD='the_password' \
     --name seo-dashboard seo-dashboard
   ```
   The SQLite DB lives on the mounted volume (`/data`), so redeploys do **not** wipe data.

See `docs/DEPLOYMENT_OPTIONS.md` for the full server/Nginx/HTTPS setup.

---

## Alternative / historical: deploy your own copy on Render

> Kept for reference. Production now runs on the company server above; Render was the
> earlier host. The Render **free** tier sleeps after ~15 min idle and resets its disk,
> so it is only suitable for a quick demo, not permanent data.

1. Put this folder on GitHub (`git init && git add . && git commit && git push`).
2. On https://render.com → **New → Blueprint** → pick the repo → Render reads `render.yaml`.
3. Set `DASHBOARD_PASSWORD` (and optionally `DASHBOARD_BASE_URL`) when prompted.
4. You get a URL like `https://<your-service>.onrender.com`. For permanent data, switch
   `render.yaml` `plan: free` → `plan: starter` and add a disk mounted at `/data`.

---

## Notes
- **Database growth:** full page HTML is stored, so the DB grows with each run. Keep it on
  a volume with room to grow; purge old runs later if needed.
- The PageSpeed API key is sent per-crawl by n8n, so it does **not** need to be set on the host.
