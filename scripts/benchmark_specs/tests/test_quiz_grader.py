"""Hidden acceptance tests for benchmark case 7: quiz_grader."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app


def test_quiz_creation_grading_and_unknown_quiz():
    client = TestClient(app)
    created = client.post(
        "/quizzes",
        json={
            "title": "Python Basics",
            "questions": [
                {"id": "q1", "answer": "a"},
                {"id": "q2", "answer": "b"},
                {"id": "q3", "answer": "c"},
                {"id": "q4", "answer": "d"},
            ],
        },
    )
    assert created.status_code == 201
    qid = created.json()["quiz_id"]

    sub1 = client.post(
        f"/quizzes/{qid}/submit",
        json={"answers": {"q1": "a", "q2": "b", "q3": "c", "q4": "x"}},
    )
    assert sub1.status_code == 200
    d1 = sub1.json()
    assert d1["score"] == 3
    assert d1["total"] == 4
    assert d1["percentage"] == pytest.approx(75.0, abs=1e-2)

    sub2 = client.post(
        f"/quizzes/{qid}/submit",
        json={"answers": {"q1": "z", "q2": "z", "q3": "z", "q4": "z"}},
    )
    assert sub2.status_code == 200
    d2 = sub2.json()
    assert d2["score"] == 0
    assert d2["percentage"] == pytest.approx(0.0, abs=1e-2)

    assert client.post("/quizzes/999999/submit", json={"answers": {}}).status_code == 404
