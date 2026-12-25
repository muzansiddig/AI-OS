"""Hidden acceptance tests for benchmark case 10: room_reservations."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def test_room_reservations_overlap_and_adjacency():
    client = TestClient(app)
    rm = client.post("/rooms", json={"name": "Conf-A"})
    assert rm.status_code == 201
    room_id = rm.json()["id"]

    # Invalid range rejected
    assert (
        client.post(
            "/reservations",
            json={"room_id": room_id, "start_hour": 14, "end_hour": 12, "organizer": "Ali"},
        ).status_code
        in (400, 422)
    )

    # Book 10-12 and adjacent 12-14 (must both succeed)
    r1 = client.post(
        "/reservations",
        json={"room_id": room_id, "start_hour": 10, "end_hour": 12, "organizer": "Ali"},
    )
    assert r1.status_code == 201

    r2 = client.post(
        "/reservations",
        json={"room_id": room_id, "start_hour": 12, "end_hour": 14, "organizer": "Mona"},
    )
    assert r2.status_code == 201

    # Overlapping 11-13 must fail with 409
    r_overlap = client.post(
        "/reservations",
        json={"room_id": room_id, "start_hour": 11, "end_hour": 13, "organizer": "Zayd"},
    )
    assert r_overlap.status_code == 409

    listed = client.get(f"/rooms/{room_id}/reservations")
    assert listed.status_code == 200
    body = listed.json()
    items = body["reservations"] if isinstance(body, dict) and "reservations" in body else body
    assert len(items) == 2

    assert client.get("/rooms/999999/reservations").status_code == 404
