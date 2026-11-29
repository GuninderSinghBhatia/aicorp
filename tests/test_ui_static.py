"""The office UI's files must revalidate on every load: a browser that mixes a cached old
index.html with a new app.js breaks the page (seen with the living office canvas)."""

from __future__ import annotations

from fastapi.testclient import TestClient

from aicorp.api.app import create_app
from aicorp.config import Settings


def test_ui_files_are_served_with_no_cache(settings: Settings) -> None:
    app = create_app(settings, fake=True, demo="todo", poll_interval_s=0.02)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        for path in ("/", "/app.js", "/iso/scene.js", "/styles.css"):
            r = client.get(path)
            assert r.status_code == 200, path
            assert r.headers.get("cache-control") == "no-cache", path
        assert "no-cache" not in client.get("/api/health").headers.get("cache-control", "")
