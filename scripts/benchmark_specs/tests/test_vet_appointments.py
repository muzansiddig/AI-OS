"""Hidden acceptance tests for benchmark case 3: vet_appointments."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def test_vet_booking_conflict_and_cancellation():
    client = TestClient(app)
    r1 = client.post(
        "/appointments",
        json={"pet_name": "Milo", "owner_name": "Sara", "vet_name": "Dr. Lin", "slot": "2026-05-01T10:00"},
    )
    assert r1.status_code == 201
    appt_id = r1.json()["id"]

    listed = client.get("/appointments")
    assert listed.status_code == 200
    body = listed.json()
    items = body["appointments"] if isinstance(body, dict) and "appointments" in body else body
    assert any(a["id"] == appt_id for a in items)

    # Double-booking same vet + slot returns 409
    conflict = client.post(
        "/appointments",
        json={"pet_name": "Rex", "owner_name": "Omar", "vet_name": "Dr. Lin", "slot": "2026-05-01T10:00"},
    )
    assert conflict.status_code == 409

    # Delete frees slot for rebooking
    deleted = client.delete(f"/appointments/{appt_id}")
    assert deleted.status_code in (200, 204)

    rebooked = client.post(
        "/appointments",
        json={"pet_name": "Rex", "owner_name": "Omar", "vet_name": "Dr. Lin", "slot": "2026-05-01T10:00"},
    )
    assert rebooked.status_code == 201

    assert client.delete("/appointments/999999").status_code == 404
