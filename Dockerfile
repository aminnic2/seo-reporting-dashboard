FROM python:3.12-slim

WORKDIR /app

# Install dependencies first (better layer caching)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# App code
COPY seo_dashboard ./seo_dashboard

# SQLite lives on a persistent disk mounted at /data (set on the host).
ENV SEO_DASHBOARD_DB=/data/seo_dashboard.sqlite3

EXPOSE 8000
# Hosts inject $PORT; default to 8000 locally.
CMD ["sh", "-c", "uvicorn seo_dashboard.app:app --host 0.0.0.0 --port ${PORT:-8000}"]
