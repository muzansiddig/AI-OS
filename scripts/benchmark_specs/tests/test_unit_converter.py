"""Hidden acceptance tests for benchmark case 1: unit_converter."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app


def test_health_and_conversions():
    client = TestClient(app)
    h = client.get("/health")
    assert h.status_code == 200
    assert h.json().get("status") == "ok"

    r1 = client.post("/convert", json={"value": 0, "from_unit": "c", "to_unit": "f"})
    assert r1.status_code == 200
    assert r1.json()["result"] == pytest.approx(32.0, abs=1e-2)

    r2 = client.post("/convert", json={"value": 100, "from_unit": "C", "to_unit": "F"})
    assert r2.status_code == 200
    assert r2.json()["result"] == pytest.approx(212.0, abs=1e-2)

    r3 = client.post("/convert", json={"value": 10, "from_unit": "km", "to_unit": "mi"})
    assert r3.status_code == 200
    assert r3.json()["result"] == pytest.approx(6.21371, abs=1e-2)

    r4 = client.post("/convert", json={"value": 5, "from_unit": "kg", "to_unit": "lb"})
    assert r4.status_code == 200
    assert r4.json()["result"] == pytest.approx(11.0231, abs=1e-2)


def test_invalid_unit_conversion_rejected():
    client = TestClient(app)
    bad1 = client.post("/convert", json={"value": 10, "from_unit": "km", "to_unit": "kg"})
    assert bad1.status_code in (400, 422)

    bad2 = client.post("/convert", json={"value": 10, "from_unit": "parsecs", "to_unit": "mi"})
    assert bad2.status_code in (400, 422)
