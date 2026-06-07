import json
import os
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient


def main() -> None:
    db_file = Path(tempfile.gettempdir()) / "seo_dashboard_smoke.sqlite3"
    if db_file.exists():
        db_file.unlink()

    os.environ["SEO_DASHBOARD_DB"] = str(db_file)

    from .app import app
    from .db import connect, rows_to_dicts

    payload_path = Path(__file__).resolve().parent.parent / "examples" / "dashboard-ingest-sample.json"
    payload = json.loads(payload_path.read_text(encoding="utf-8"))

    client = TestClient(app)

    health = client.get("/healthz")
    assert health.status_code == 200, health.text
    assert health.json()["status"] == "ok"

    ingest = client.post("/ingest", json=payload)
    assert ingest.status_code == 200, ingest.text
    body = ingest.json()
    assert body["status"] == "ok"
    assert body["pages_stored"] == 1
    assert body["tasks_created"] >= 0

    dashboard = client.get(body["dashboard_url"])
    assert dashboard.status_code == 200, dashboard.text
    assert "Run" in dashboard.text
    assert "ringe-fuer-frauen" in dashboard.text
    assert "Overall Website Health" in dashboard.text
    assert "robots.txt" in dashboard.text
    assert "Proper 404 Page" in dashboard.text

    with connect(db_file) as conn:
        pages = rows_to_dicts(conn.execute("SELECT * FROM pages").fetchall())
        tasks = rows_to_dicts(conn.execute("SELECT * FROM tasks").fetchall())
        keyword_rows = rows_to_dicts(conn.execute("SELECT * FROM keyword_data").fetchall())
        checks = rows_to_dicts(conn.execute("SELECT * FROM checks").fetchall())

    assert len(pages) == 1
    assert len(keyword_rows) == 2
    assert any(check["check_type"] == "keyword_density" for check in checks)
    assert any(check["check_type"] == "page_core_web_vitals_lcp" for check in checks)
    assert any(check["check_type"] == "text_relevance_input" for check in checks)
    assert any("gold ringe" in (check["detail"] or "") for check in checks)

    page_detail = client.get(f"/pages/{pages[0]['id']}")
    assert page_detail.status_code == 200, page_detail.text
    assert "gold ringe" in page_detail.text
    assert "Each Page Health" in page_detail.text
    assert "Keyword Check" in page_detail.text
    assert "Readability" in page_detail.text

    print(
        json.dumps(
            {
                "status": "ok",
                "dashboard_url": body["dashboard_url"],
                "pages": len(pages),
                "keyword_rows": len(keyword_rows),
                "checks": len(checks),
                "tasks": len(tasks),
                "db": str(db_file),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
