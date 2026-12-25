"""Hidden acceptance tests for benchmark case 6: inventory_stock."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def test_inventory_create_adjust_and_oversell_rejection():
    client = TestClient(app)
    assert client.post("/items", json={"sku": "BAD-1", "name": "Invalid", "quantity": -1}).status_code in (400, 422)

    created = client.post("/items", json={"sku": "BOLT-10", "name": "M6 Bolt", "quantity": 10})
    assert created.status_code == 201
    assert created.json()["quantity"] == 10

    r_add = client.post("/items/BOLT-10/adjust", json={"delta": 5})
    assert r_add.status_code == 200
    assert r_add.json()["quantity"] == 15

    r_sub = client.post("/items/BOLT-10/adjust", json={"delta": -4})
    assert r_sub.status_code == 200
    assert r_sub.json()["quantity"] == 11

    # Oversell rejected without mutating stock
    r_bad = client.post("/items/BOLT-10/adjust", json={"delta": -50})
    assert r_bad.status_code in (400, 409)

    after = client.get("/items/BOLT-10")
    assert after.status_code == 200
    assert after.json()["quantity"] == 11

    assert client.get("/items/UNKNOWN-99").status_code == 404
    assert client.post("/items/UNKNOWN-99/adjust", json={"delta": 1}).status_code == 404
