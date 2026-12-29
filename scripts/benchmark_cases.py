"""10 fixed non-task-manager software requests and pre-written hidden acceptance tests for the live Ollama benchmark."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BenchmarkSpec:
    case_id: str
    title: str
    prompt: str
    acceptance_test_code: str


BENCHMARK_CASES: list[BenchmarkSpec] = [
    BenchmarkSpec(
        case_id="unit_converter",
        title="Unit Converter API",
        prompt=(
            "Build a Python FastAPI service in app.py (exposing `app = FastAPI()`) for a Unit Converter API.\n"
            "Fixed API Contract:\n"
            "- POST /convert accepts JSON {\"value\": float, \"from_unit\": str, \"to_unit\": str}.\n"
            "- Support km<->mi, c<->f, kg<->lb (case-insensitive).\n"
            "- Return 200 JSON {\"result\": float, \"from_unit\": str, \"to_unit\": str}.\n"
            "- Return 400 or 422 for unsupported or mismatched unit pairs."
        ),
        acceptance_test_code="""import importlib, sys
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
app = importlib.import_module("app").app
client = TestClient(app)

def test_unit_conversions():
    r1 = client.post("/convert", json={"value": 10.0, "from_unit": "km", "to_unit": "mi"})
    assert r1.status_code == 200
    assert abs(r1.json()["result"] - 6.21371) < 0.05

    r2 = client.post("/convert", json={"value": 0.0, "from_unit": "c", "to_unit": "f"})
    assert r2.status_code == 200
    assert abs(r2.json()["result"] - 32.0) < 0.01

    r3 = client.post("/convert", json={"value": 10.0, "from_unit": "kg", "to_unit": "lb"})
    assert r3.status_code == 200
    assert abs(r3.json()["result"] - 22.0462) < 0.1

    r_bad = client.post("/convert", json={"value": 5.0, "from_unit": "km", "to_unit": "kg"})
    assert r_bad.status_code in (400, 422)
""",
    ),
    BenchmarkSpec(
        case_id="library_loans",
        title="Library Book Loan System",
        prompt=(
            "Build a Python FastAPI service in app.py (exposing `app = FastAPI()`) for a Library Book Loan System.\n"
            "Fixed API Contract:\n"
            "- POST /books {\"title\": str, \"isbn\": str} -> 200/201 JSON with \"id\" and \"available\": true.\n"
            "- POST /loans {\"book_id\": str|int, \"borrower\": str} -> 200/201 JSON with \"loan_id\" (or \"id\") and marks book unavailable; return 400/409 if book already loaned.\n"
            "- POST /loans/{loan_id}/return -> 200 JSON and marks book available again."
        ),
        acceptance_test_code="""import importlib, sys
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
app = importlib.import_module("app").app
client = TestClient(app)

def test_library_loan_lifecycle():
    b = client.post("/books", json={"title": "Clean Architecture", "isbn": "9780134494166"})
    assert b.status_code in (200, 201)
    book_id = b.json()["id"]

    l1 = client.post("/loans", json={"book_id": book_id, "borrower": "Alice"})
    assert l1.status_code in (200, 201)
    loan_id = l1.json().get("loan_id") or l1.json().get("id")
    assert loan_id is not None

    l_dup = client.post("/loans", json={"book_id": book_id, "borrower": "Bob"})
    assert l_dup.status_code in (400, 409)

    ret = client.post(f"/loans/{loan_id}/return")
    assert ret.status_code == 200

    l2 = client.post("/loans", json={"book_id": book_id, "borrower": "Bob"})
    assert l2.status_code in (200, 201)
""",
    ),
    BenchmarkSpec(
        case_id="clinic_appointments",
        title="Clinic Appointment Booking",
        prompt=(
            "Build a Python FastAPI service in app.py (exposing `app = FastAPI()`) for Clinic Appointment Booking.\n"
            "Fixed API Contract:\n"
            "- POST /appointments {\"doctor\": str, \"patient\": str, \"slot\": str} -> 200/201 JSON.\n"
            "- Double-booking the same doctor and slot MUST return 409.\n"
            "- GET /appointments -> 200 JSON list of appointments."
        ),
        acceptance_test_code="""import importlib, sys
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
app = importlib.import_module("app").app
client = TestClient(app)

def test_appointment_conflict_and_listing():
    r1 = client.post("/appointments", json={"doctor": "Dr. Lee", "patient": "Sam", "slot": "2026-05-01T10:00"})
    assert r1.status_code in (200, 201)

    r_conflict = client.post("/appointments", json={"doctor": "Dr. Lee", "patient": "Mia", "slot": "2026-05-01T10:00"})
    assert r_conflict.status_code == 409

    r_list = client.get("/appointments")
    assert r_list.status_code == 200
    assert len(r_list.json()) >= 1
""",
    ),
    BenchmarkSpec(
        case_id="url_shortener",
        title="URL Shortener API",
        prompt=(
            "Build a Python FastAPI service in app.py (exposing `app = FastAPI()`) for a URL Shortener.\n"
            "Fixed API Contract:\n"
            "- POST /shorten {\"url\": str} -> 200/201 JSON {\"code\": str, \"url\": str}.\n"
            "- GET /{code} -> 200 JSON {\"url\": str} (or 307/302 redirect with Location header to url).\n"
            "- Unknown code returns 404."
        ),
        acceptance_test_code="""import importlib, sys
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
app = importlib.import_module("app").app
client = TestClient(app)

def test_url_shortener():
    r = client.post("/shorten", json={"url": "https://example.org/docs"})
    assert r.status_code in (200, 201)
    code = r.json()["code"]
    assert isinstance(code, str) and len(code) >= 3

    g = client.get(f"/{code}", follow_redirects=False)
    assert g.status_code in (200, 302, 307)
    if g.status_code == 200:
        assert g.json()["url"] == "https://example.org/docs"
    else:
        assert g.headers.get("location") == "https://example.org/docs"

    assert client.get("/nonexistent_xyz_999", follow_redirects=False).status_code == 404
""",
    ),
    BenchmarkSpec(
        case_id="expense_tracker",
        title="Expense Tracker API",
        prompt=(
            "Build a Python FastAPI service in app.py (exposing `app = FastAPI()`) for an Expense Tracker.\n"
            "Fixed API Contract:\n"
            "- POST /expenses {\"category\": str, \"amount\": float, \"note\": str} -> 200/201 JSON (reject amount <= 0 with 400/422).\n"
            "- GET /summary -> 200 JSON {\"total\": float, \"by_category\": dict[str, float]}."
        ),
        acceptance_test_code="""import importlib, sys
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
app = importlib.import_module("app").app
client = TestClient(app)

def test_expense_tracker_summary():
    assert client.post("/expenses", json={"category": "food", "amount": -5, "note": "bad"}).status_code in (400, 422)
    assert client.post("/expenses", json={"category": "food", "amount": 12.5, "note": "lunch"}).status_code in (200, 201)
    assert client.post("/expenses", json={"category": "travel", "amount": 30.0, "note": "train"}).status_code in (200, 201)
    assert client.post("/expenses", json={"category": "food", "amount": 7.5, "note": "coffee"}).status_code in (200, 201)

    s = client.get("/summary")
    assert s.status_code == 200
    body = s.json()
    assert abs(body["total"] - 50.0) < 0.01
    assert abs(body["by_category"]["food"] - 20.0) < 0.01
    assert abs(body["by_category"]["travel"] - 30.0) < 0.01
""",
    ),
    BenchmarkSpec(
        case_id="inventory_stock",
        title="Inventory Stock API",
        prompt=(
            "Build a Python FastAPI service in app.py (exposing `app = FastAPI()`) for Inventory Stock Management.\n"
            "Fixed API Contract:\n"
            "- POST /items {\"sku\": str, \"quantity\": int} -> 200/201 JSON {\"sku\": str, \"quantity\": int}.\n"
            "- POST /items/{sku}/adjust {\"delta\": int} -> updates quantity; if resulting quantity < 0, reject with 400 or 409 without changing stock."
        ),
        acceptance_test_code="""import importlib, sys
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
app = importlib.import_module("app").app
client = TestClient(app)

def test_inventory_non_negative():
    r1 = client.post("/items", json={"sku": "SKU-1", "quantity": 10})
    assert r1.status_code in (200, 201)

    r2 = client.post("/items/SKU-1/adjust", json={"delta": -4})
    assert r2.status_code == 200
    assert r2.json()["quantity"] == 6

    r_neg = client.post("/items/SKU-1/adjust", json={"delta": -10})
    assert r_neg.status_code in (400, 409)

    r3 = client.post("/items/SKU-1/adjust", json={"delta": 0})
    assert r3.status_code == 200
    assert r3.json()["quantity"] == 6
""",
    ),
    BenchmarkSpec(
        case_id="invoice_calculator",
        title="Invoice Calculator API",
        prompt=(
            "Build a Python FastAPI service in app.py (exposing `app = FastAPI()`) for an Invoice Calculator.\n"
            "Fixed API Contract:\n"
            "- POST /invoices {\"items\": [{\"name\": str, \"qty\": int, \"unit_price\": float}], \"discount_pct\": float, \"tax_pct\": float}\n"
            "- Return 200/201 JSON with {\"subtotal\": float, \"discount\": float, \"tax\": float, \"total\": float} rounded to 2 decimals."
        ),
        acceptance_test_code="""import importlib, sys
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
app = importlib.import_module("app").app
client = TestClient(app)

def test_invoice_calculation():
    r = client.post(
        "/invoices",
        json={
            "items": [{"name": "Widget", "qty": 2, "unit_price": 50.0}, {"name": "Cable", "qty": 1, "unit_price": 20.0}],
            "discount_pct": 10.0,
            "tax_pct": 15.0,
        },
    )
    assert r.status_code in (200, 201)
    body = r.json()
    assert body["subtotal"] == 120.0
    assert body["discount"] == 12.0
    assert body["tax"] == 16.2
    assert body["total"] == 124.2
""",
    ),
    BenchmarkSpec(
        case_id="event_rsvp",
        title="Event RSVP & Capacity API",
        prompt=(
            "Build a Python FastAPI service in app.py (exposing `app = FastAPI()`) for Event RSVP & Capacity.\n"
            "Fixed API Contract:\n"
            "- POST /events {\"title\": str, \"capacity\": int} -> 200/201 JSON {\"id\": str|int, \"capacity\": int}.\n"
            "- POST /events/{event_id}/rsvp {\"email\": str} -> 200/201 JSON; reject duplicate email or full capacity with 400 or 409."
        ),
        acceptance_test_code="""import importlib, sys
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
app = importlib.import_module("app").app
client = TestClient(app)

def test_event_rsvp_capacity_and_dedup():
    ev = client.post("/events", json={"title": "AI Meetup", "capacity": 2})
    assert ev.status_code in (200, 201)
    eid = ev.json()["id"]

    assert client.post(f"/events/{eid}/rsvp", json={"email": "a@ex.com"}).status_code in (200, 201)
    assert client.post(f"/events/{eid}/rsvp", json={"email": "a@ex.com"}).status_code in (400, 409)
    assert client.post(f"/events/{eid}/rsvp", json={"email": "b@ex.com"}).status_code in (200, 201)
    assert client.post(f"/events/{eid}/rsvp", json={"email": "c@ex.com"}).status_code in (400, 409)
""",
    ),
    BenchmarkSpec(
        case_id="note_vault",
        title="Markdown Note Vault API",
        prompt=(
            "Build a Python FastAPI service in app.py (exposing `app = FastAPI()`) for a Markdown Note Vault.\n"
            "Fixed API Contract:\n"
            "- POST /notes {\"title\": str, \"body\": str} -> 200/201 JSON {\"id\": str|int, \"title\": str, \"body\": str}.\n"
            "- GET /notes?q=keyword -> 200 JSON list of matching notes (case-insensitive substring in title or body).\n"
            "- DELETE /notes/{note_id} -> 200/204 JSON; subsequent GET /notes omits it."
        ),
        acceptance_test_code="""import importlib, sys
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
app = importlib.import_module("app").app
client = TestClient(app)

def test_note_vault_crud_and_search():
    n1 = client.post("/notes", json={"title": "FastAPI Tips", "body": "Use Pydantic models"})
    n2 = client.post("/notes", json={"title": "Docker Notes", "body": "Read-only rootfs"})
    assert n1.status_code in (200, 201)
    assert n2.status_code in (200, 201)
    nid = n1.json()["id"]

    res = client.get("/notes?q=pydantic")
    assert res.status_code == 200
    assert len(res.json()) == 1

    d = client.delete(f"/notes/{nid}")
    assert d.status_code in (200, 204)
    res_after = client.get("/notes?q=pydantic")
    assert res_after.status_code == 200
    assert len(res_after.json()) == 0
""",
    ),
    BenchmarkSpec(
        case_id="coupon_validator",
        title="Coupon Validator API",
        prompt=(
            "Build a Python FastAPI service in app.py (exposing `app = FastAPI()`) for a Coupon Validator.\n"
            "Fixed API Contract:\n"
            "- POST /coupons {\"code\": str, \"discount_pct\": float, \"max_uses\": int, \"expires_at\": str} (ISO date YYYY-MM-DD) -> 200/201.\n"
            "- POST /coupons/redeem {\"code\": str, \"today\": str} -> 200 JSON {\"discount_pct\": float, \"remaining_uses\": int}; return 400/404/409 if expired (today > expires_at), unknown, or uses exhausted."
        ),
        acceptance_test_code="""import importlib, sys
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
app = importlib.import_module("app").app
client = TestClient(app)

def test_coupon_redeem_limits_and_expiry():
    c = client.post("/coupons", json={"code": "SAVE20", "discount_pct": 20.0, "max_uses": 1, "expires_at": "2026-12-31"})
    assert c.status_code in (200, 201)

    r_exp = client.post("/coupons/redeem", json={"code": "SAVE20", "today": "2027-01-01"})
    assert r_exp.status_code in (400, 409)

    r_ok = client.post("/coupons/redeem", json={"code": "SAVE20", "today": "2026-06-01"})
    assert r_ok.status_code == 200
    assert r_ok.json()["discount_pct"] == 20.0
    assert r_ok.json()["remaining_uses"] == 0

    r_exhausted = client.post("/coupons/redeem", json={"code": "SAVE20", "today": "2026-06-01"})
    assert r_exhausted.status_code in (400, 409)
""",
    ),
]
