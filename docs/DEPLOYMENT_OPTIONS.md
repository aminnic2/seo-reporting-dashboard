# Deployment options

This is a **Python 3.12 / FastAPI** app (SQLite database, server-rendered HTML dashboard).
It must run as a **long-lived process** that:
- serves HTTP,
- makes **outbound** requests (it crawls websites + calls Google PageSpeed),
- runs a **background crawl task** (~6–8 min per run),
- writes to a **persistent** SQLite file.

> ⚠️ Plain **FTP / shared PHP hosting cannot run this app.** FTP only uploads files;
> it does not run a Python process. You need a host that supports Python apps, Docker,
> or a VPS with SSH — or you keep the app on Render and just point a domain at it.

---

## Current deployment (Render)
- Hosted on **Render** (Docker) from this repo. Render reads `render.yaml`.
- URL: `https://seo-dashboard-vlyv.onrender.com`
- Env vars: `SEO_DASHBOARD_DB` (SQLite path), `DASHBOARD_USER`, `DASHBOARD_PASSWORD` (Basic Auth on the viewer pages; `/crawl` and `/healthz` stay open for n8n).
- ⚠️ The **free** Render plan **sleeps after ~15 min idle and resets its disk** (data not permanent). For permanent data: set `plan: starter` + add a disk in `render.yaml`, or use Option B.

---

## Option A — Keep Render, point the company domain/subdomain at it (recommended if they only do DNS)
The company does **not** need to run Python — just add **one DNS record**:
- `seo.companydomain.com`  →  **CNAME**  →  `seo-dashboard-vlyv.onrender.com`
- Then add `seo.companydomain.com` as a **Custom Domain** in the Render service (Render issues HTTPS automatically).

Result: branded URL, app stays on Render. Note the free-tier sleep/reset still applies until you move to a paid plan or Option B.

---

## Option B — Deploy on a company server / VPS (best for "always on + permanent data")
Use this if the server supports:
- Python 3.12 + `uvicorn` (or Docker),
- a process manager (systemd) or Docker `--restart`,
- a reverse proxy (Nginx) + HTTPS (certbot/Let's Encrypt),
- persistent storage for the SQLite file (or Postgres later).

**Docker (simplest):**
```bash
git clone <repo> && cd <repo>
docker build -t seo-dashboard .
docker run -d --restart unless-stopped -p 127.0.0.1:8000:8000 \
  -v /opt/seo-data:/data \
  -e SEO_DASHBOARD_DB=/data/seo_dashboard.sqlite3 \
  -e DASHBOARD_USER=director -e DASHBOARD_PASSWORD='choose_a_password' \
  --name seo-dashboard seo-dashboard
```
**Nginx** → `proxy_pass http://127.0.0.1:8000;`, then **certbot** for HTTPS on the subdomain.
Point `seo.companydomain.com` (A record) → the server's public IP.

**Without Docker:** `python3.12 -m venv venv && venv/bin/pip install -r requirements.txt`,
run `uvicorn seo_dashboard.app:app --host 0.0.0.0 --port 8000` under **systemd**, with the same
env vars, behind Nginx.

---

## Option C — They only provide FTP / shared PHP hosting
- The FastAPI backend **cannot run there**.
- Keep the **backend on Render or a VPS** (Option A/B).
- The shared host can, at most, serve a **static landing page** or **redirect** to the real app URL.
- (If we ever split off a static frontend, it could be uploaded by FTP and call the backend API — not needed today.)

---

## Questions to ask the hosting provider / company
1. Do they support **Python apps** (cPanel "Setup Python App" / Passenger), or PHP/HTML only?
2. Do they support **Docker**?
3. Do they give **SSH** access, or **only FTP**?
4. Can they configure **DNS / a CNAME or A record** for a subdomain?
5. Do they want the dashboard under a **subdomain** (e.g. `seo.companydomain.com`)?
6. Do they require **database backups** (and how often)?
7. Is **password protection** enough, or do they need **per-client user accounts** (multi-tenant)?

---

## How to redeploy
- **Render:** push to the connected GitHub branch — Render auto-builds and redeploys. (Or "Manual Deploy" in the Render dashboard.)
- **VPS (Docker):** `git pull && docker build -t seo-dashboard . && docker rm -f seo-dashboard && docker run ...` (same run command).
- The **SQLite database is on the mounted volume** (`/data`), so redeploys do not wipe data.
