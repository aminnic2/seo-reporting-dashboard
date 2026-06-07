# Deploy the SEO Dashboard (permanent, password-protected link)

Goal: a stable URL like `https://seo-dashboard-xxxx.onrender.com/runs/1` that works 24/7
(even when your laptop is off) and asks the director for a password.

We use **Render** (beginner-friendly, supports Docker, no credit card on free).

**Free tier (what we're using):** $0, no card. ⚠️ It **sleeps after ~15 min idle** and
**resets the database** on wake — so it's perfect for a live demo (deploy → crawl → send
link → director views within the session), but data is not saved for days. To make it
permanent later: in `render.yaml` change `plan: free` → `plan: starter` and add a disk
(see the "permanent" note at the bottom). That's ~$7/mo.

---

## What's in this folder
- `seo_dashboard/` — the app
- `requirements.txt`, `Dockerfile` — how it builds
- `render.yaml` — auto-config for Render (service + disk + env vars)
- `.gitignore` — keeps the database/junk out of git

---

## Step 1 — Put this folder on GitHub
You need a free GitHub account. In this folder (`seo-dashboard-deploy`):

```bash
git init
git add .
git commit -m "SEO dashboard"
```
Then create a new **empty** repo on github.com (e.g. `seo-dashboard`) and push:
```bash
git remote add origin https://github.com/<you>/seo-dashboard.git
git branch -M main
git push -u origin main
```

## Step 2 — Create the service on Render
1. Sign up at **https://render.com** (log in with GitHub).
2. **New → Blueprint** → pick your `seo-dashboard` repo → Render reads `render.yaml`.
3. It creates a web service with a 2 GB disk. When prompted, set **`DASHBOARD_PASSWORD`**
   to a password of your choice (this is what the director will type).
4. Click **Apply / Create** and wait ~3–5 min for the first build.
5. You get a URL like **`https://seo-dashboard-xxxx.onrender.com`**.

> Not using Blueprint? **New → Web Service → your repo → Runtime: Docker**, then add a
> **Disk** (mount path `/data`, 2 GB) and these env vars:
> `SEO_DASHBOARD_DB=/data/seo_dashboard.sqlite3`, `DASHBOARD_USER=director`,
> `DASHBOARD_PASSWORD=<your password>`.

## Step 3 — Point n8n at the permanent URL
In Workflow 1, update the two HTTP node URLs from the temporary `trycloudflare.com`
to your Render URL:
- **Start Full-Site Crawl** → `https://seo-dashboard-xxxx.onrender.com/crawl`
- (`POST Dashboard Ingest` is unused now, but update it too if present)

Now the **whole pipeline is laptop-independent**: submit the form → Render crawls →
results live at the permanent URL.

## Step 4 — Run one crawl, then share the link
1. Submit the n8n form once (or POST to `/crawl`) so the hosted dashboard has a run.
2. Send the director:
   - **Link:** `https://seo-dashboard-xxxx.onrender.com/` (or a specific `/runs/<id>`)
   - **Username:** `director`  ·  **Password:** the one you set
3. He opens it in any browser, types the password, sees the live report. Done.

---

## Notes
- **First request after idle** may take ~30–60 s to wake (Starter stays warm; only matters
  on free). The `/healthz` check keeps it monitored.
- **Database growth:** full page HTML is stored, so the DB grows with each run. 2 GB holds
  many runs; bump the disk or purge old runs later if needed.
- **Alternative host:** Railway (railway.app) works the same way — Docker + a Volume mounted
  at `/data`, same env vars. Slightly cheaper, also simple.
- The PageSpeed API key is sent per-crawl by n8n, so it does **not** need to be set on the host.
