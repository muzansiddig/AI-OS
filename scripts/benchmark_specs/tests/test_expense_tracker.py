"""Hidden acceptance tests for benchmark case 4: expense_tracker."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app


def test_expenses_filtering_summary_and_validation():
    client = TestClient(app)
    assert client.post("/expenses", json={"category": "food", "amount": 12.5, "note": "lunch"}).status_code == 201
    assert client.post("/expenses", json={"category": "food", "amount": 7.5, "note": "coffee"}).status_code == 201
    assert client.post("/expenses", json={"category": "transit", "amount": 5.0, "note": "bus"}).status_code == 201

    # Reject non-positive amounts
    assert client.post("/expenses", json={"category": "food", "amount": 0}).status_code in (400, 422)
    assert client.post("/expenses", json={"category": "food", "amount": -10}).status_code in (400, 422)

    # Category filter
    food_resp = client.get("/expenses", params={"category": "food"})
    assert food_resp.status_code == 200
    body = food_resp.json()
    items = body["expenses"] if isinstance(body, dict) and "expenses" in body else body
    assert len(items) == 2
    assert all(i["category"] == "food" for i in items)

    # Summary totals
    summ = client.get("/summary")
    assert summ.status_code == 200
    sdata = summ.json()
    assert sdata["total"] == pytest.approx(25.0, abs=1e-2)
    assert sdata["by_category"]["food"] == pytest.approx(20.0, abs=1e-2)
    assert sdata["by_category"]["transit"] == pytest.approx(5.0, abs=1e-2)
