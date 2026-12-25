"""Hidden acceptance tests for benchmark case 5: url_shortener."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def test_shorten_resolve_hits_and_validation():
    client = TestClient(app)
    bad = client.post("/shorten", json={"url": "ftp://example.com/file"})
    assert bad.status_code in (400, 422)

    created = client.post("/shorten", json={"url": "https://example.org/docs/guide"})
    assert created.status_code == 201
    code = created.json()["code"]
    assert isinstance(code, str) and len(code) >= 2

    r1 = client.get(f"/resolve/{code}")
    assert r1.status_code == 200
    assert r1.json()["url"] == "https://example.org/docs/guide"
    assert r1.json()["hits"] == 1

    r2 = client.get(f"/resolve/{code}")
    assert r2.status_code == 200
    assert r2.json()["hits"] == 2

    assert client.get("/resolve/nonexistent_code_999").status_code == 404
