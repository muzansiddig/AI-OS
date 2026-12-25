"""Hidden acceptance tests for benchmark case 2: library_loans."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def test_library_loan_lifecycle_and_conflict():
    client = TestClient(app)
    b = client.post("/books", json={"title": "Clean Architecture", "author": "R. Martin"})
    assert b.status_code == 201
    book = b.json()
    book_id = book["id"]
    assert book["available"] is True

    loan = client.post("/loans", json={"book_id": book_id, "borrower": "Alice"})
    assert loan.status_code == 201
    loan_data = loan.json()
    loan_id = loan_data["loan_id"]
    assert loan_data["returned"] is False

    # Book is now unavailable; double checkout must return 409
    b_after = client.get(f"/books/{book_id}")
    assert b_after.status_code == 200
    assert b_after.json()["available"] is False

    dup = client.post("/loans", json={"book_id": book_id, "borrower": "Bob"})
    assert dup.status_code == 409

    # Return restores availability
    ret = client.post(f"/loans/{loan_id}/return")
    assert ret.status_code == 200
    assert ret.json()["returned"] is True

    b_restored = client.get(f"/books/{book_id}")
    assert b_restored.status_code == 200
    assert b_restored.json()["available"] is True

    # Unknown book returns 404
    assert client.get("/books/999999").status_code == 404
