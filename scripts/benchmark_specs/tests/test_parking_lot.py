"""Hidden acceptance tests for benchmark case 8: parking_lot."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def test_parking_capacity_duplicates_and_exit():
    client = TestClient(app)
    cfg = client.post("/configure", json={"capacity": 2})
    assert cfg.status_code == 200

    assert client.post("/enter", json={"plate": "ABC-1"}).status_code in (200, 201)
    assert client.post("/enter", json={"plate": "ABC-1"}).status_code == 409
    assert client.post("/enter", json={"plate": "XYZ-2"}).status_code in (200, 201)

    st_full = client.get("/status")
    assert st_full.status_code == 200
    assert st_full.json() == {"capacity": 2, "occupied": 2, "available": 0}

    # Lot is full
    assert client.post("/enter", json={"plate": "FULL-3"}).status_code == 409

    # Exit frees a spot
    ex = client.post("/exit", json={"plate": "ABC-1"})
    assert ex.status_code == 200
    assert ex.json()["occupied"] == 1

    st_after = client.get("/status")
    assert st_after.status_code == 200
    assert st_after.json() == {"capacity": 2, "occupied": 1, "available": 1}

    assert client.post("/exit", json={"plate": "NOT-HERE"}).status_code == 404
