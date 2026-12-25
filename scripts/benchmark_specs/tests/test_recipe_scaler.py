"""Hidden acceptance tests for benchmark case 9: recipe_scaler."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app


def test_recipe_scaling_and_validation():
    client = TestClient(app)
    created = client.post(
        "/recipes",
        json={
            "name": "Pancakes",
            "servings": 2,
            "ingredients": [
                {"name": "flour", "amount": 100.0, "unit": "g"},
                {"name": "milk", "amount": 200.0, "unit": "ml"},
            ],
        },
    )
    assert created.status_code == 201
    rid = created.json()["id"]

    scaled = client.get(f"/recipes/{rid}/scale", params={"servings": 5})
    assert scaled.status_code == 200
    body = scaled.json()
    assert body["servings"] == pytest.approx(5.0, abs=1e-2)
    by_name = {i["name"]: i["amount"] for i in body["ingredients"]}
    assert by_name["flour"] == pytest.approx(250.0, abs=1e-2)
    assert by_name["milk"] == pytest.approx(500.0, abs=1e-2)

    assert client.get(f"/recipes/{rid}/scale", params={"servings": 0}).status_code in (400, 422)
    assert client.get(f"/recipes/{rid}/scale", params={"servings": -2}).status_code in (400, 422)
    assert client.get("/recipes/999999/scale", params={"servings": 4}).status_code == 404
