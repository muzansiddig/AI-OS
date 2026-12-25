"""10 diverse, non-task-manager software engineering benchmark requests with fixed FastAPI API contracts."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BenchmarkCase:
    case_id: str
    title: str
    prompt: str
    test_file: str


BENCHMARK_CASES: tuple[BenchmarkCase, ...] = (
    BenchmarkCase(
        case_id="unit_converter",
        title="Unit Converter API",
        test_file="test_unit_converter.py",
        prompt=(
            "Build a small Python FastAPI unit converter service in app/main.py (and app/__init__.py) "
            "exporting `app = FastAPI()`. Do not build a task manager.\n"
            "Fixed API contract:\n"
            "- GET /health -> HTTP 200 JSON {\"status\": \"ok\"}\n"
            "- POST /convert with JSON {\"value\": float, \"from_unit\": str, \"to_unit\": str} -> "
            "HTTP 200 JSON {\"result\": float}\n"
            "  Supported case-insensitive unit pairs: km <-> mi (1 km = 0.621371 mi), "
            "c <-> f (F = C * 9/5 + 32), kg <-> lb (1 kg = 2.20462 lb), plus same-unit identity.\n"
            "- Return HTTP 400 or 422 for unsupported units or incompatible unit conversions."
        ),
    ),
    BenchmarkCase(
        case_id="library_loans",
        title="Library Book Loan API",
        test_file="test_library_loans.py",
        prompt=(
            "Build a small Python FastAPI library book loan service in app/main.py (and app/__init__.py) "
            "exporting `app = FastAPI()`. Do not build a task manager.\n"
            "Fixed API contract:\n"
            "- POST /books with JSON {\"title\": str, \"author\": str} -> HTTP 201 JSON "
            "{\"id\": int|str, \"title\": str, \"author\": str, \"available\": true}\n"
            "- GET /books/{book_id} -> HTTP 200 JSON book object, or HTTP 404 if not found\n"
            "- POST /loans with JSON {\"book_id\": int|str, \"borrower\": str} -> HTTP 201 JSON "
            "{\"loan_id\": int|str, \"book_id\": int|str, \"returned\": false}; sets book available=false; "
            "returns HTTP 404 if book does not exist and HTTP 409 if book is already loaned out\n"
            "- POST /loans/{loan_id}/return -> HTTP 200 JSON {\"loan_id\": ..., \"returned\": true} "
            "and restores book available=true; returns HTTP 404 if loan does not exist."
        ),
    ),
    BenchmarkCase(
        case_id="vet_appointments",
        title="Veterinary Clinic Appointment Booking API",
        test_file="test_vet_appointments.py",
        prompt=(
            "Build a small Python FastAPI veterinary clinic appointment booking service in app/main.py "
            "(and app/__init__.py) exporting `app = FastAPI()`. Do not build a task manager.\n"
            "Fixed API contract:\n"
            "- POST /appointments with JSON {\"pet_name\": str, \"owner_name\": str, \"vet_name\": str, \"slot\": str} "
            "-> HTTP 201 JSON {\"id\": int|str, \"pet_name\": str, \"owner_name\": str, \"vet_name\": str, \"slot\": str}; "
            "return HTTP 409 if the same vet_name and slot are already booked\n"
            "- GET /appointments -> HTTP 200 JSON list of appointments (or {\"appointments\": [...]})\n"
            "- DELETE /appointments/{appointment_id} -> HTTP 200 or 204 and frees that vet+slot for rebooking; "
            "return HTTP 404 if appointment_id does not exist."
        ),
    ),
    BenchmarkCase(
        case_id="expense_tracker",
        title="Personal Expense Tracker API",
        test_file="test_expense_tracker.py",
        prompt=(
            "Build a small Python FastAPI personal expense tracker service in app/main.py (and app/__init__.py) "
            "exporting `app = FastAPI()`. Do not build a task manager.\n"
            "Fixed API contract:\n"
            "- POST /expenses with JSON {\"category\": str, \"amount\": float, \"note\": str = \"\"} -> "
            "HTTP 201 JSON {\"id\": int|str, \"category\": str, \"amount\": float, \"note\": str}; "
            "reject amount <= 0 with HTTP 400 or 422\n"
            "- GET /expenses (optional query param `category`) -> HTTP 200 JSON list of expenses "
            "(or {\"expenses\": [...]}) filtered by category when provided\n"
            "- GET /summary -> HTTP 200 JSON {\"total\": float, \"by_category\": {category: float}}."
        ),
    ),
    BenchmarkCase(
        case_id="url_shortener",
        title="URL Shortener API",
        test_file="test_url_shortener.py",
        prompt=(
            "Build a small Python FastAPI URL shortener service in app/main.py (and app/__init__.py) "
            "exporting `app = FastAPI()`. Do not build a task manager.\n"
            "Fixed API contract:\n"
            "- POST /shorten with JSON {\"url\": str} -> HTTP 201 JSON {\"code\": str, \"url\": str}; "
            "reject URLs not starting with http:// or https:// with HTTP 400 or 422\n"
            "- GET /resolve/{code} -> HTTP 200 JSON {\"url\": str, \"hits\": int} incrementing `hits` by 1 "
            "on every call (1 on first resolve, 2 on second resolve); return HTTP 404 for unknown code."
        ),
    ),
    BenchmarkCase(
        case_id="inventory_stock",
        title="Warehouse Inventory Stock API",
        test_file="test_inventory_stock.py",
        prompt=(
            "Build a small Python FastAPI warehouse inventory service in app/main.py (and app/__init__.py) "
            "exporting `app = FastAPI()`. Do not build a task manager.\n"
            "Fixed API contract:\n"
            "- POST /items with JSON {\"sku\": str, \"name\": str, \"quantity\": int} -> HTTP 201 JSON "
            "{\"sku\": str, \"name\": str, \"quantity\": int}; reject negative initial quantity with HTTP 400 or 422\n"
            "- GET /items/{sku} -> HTTP 200 JSON item object, or HTTP 404 if unknown SKU\n"
            "- POST /items/{sku}/adjust with JSON {\"delta\": int} -> HTTP 200 JSON {\"sku\": str, \"quantity\": int}; "
            "return HTTP 404 if SKU does not exist; return HTTP 400 or 409 without changing stock if quantity + delta < 0."
        ),
    ),
    BenchmarkCase(
        case_id="quiz_grader",
        title="Multiple-Choice Quiz Grader API",
        test_file="test_quiz_grader.py",
        prompt=(
            "Build a small Python FastAPI multiple-choice quiz grader service in app/main.py (and app/__init__.py) "
            "exporting `app = FastAPI()`. Do not build a task manager.\n"
            "Fixed API contract:\n"
            "- POST /quizzes with JSON {\"title\": str, \"questions\": [{\"id\": str, \"answer\": str}]} -> "
            "HTTP 201 JSON {\"quiz_id\": int|str, \"title\": str, \"total\": int}\n"
            "- POST /quizzes/{quiz_id}/submit with JSON {\"answers\": {question_id: chosen_answer}} -> "
            "HTTP 200 JSON {\"score\": int, \"total\": int, \"percentage\": float}; "
            "percentage is round((score / total) * 100.0, 2); return HTTP 404 for unknown quiz_id."
        ),
    ),
    BenchmarkCase(
        case_id="parking_lot",
        title="Parking Garage Occupancy API",
        test_file="test_parking_lot.py",
        prompt=(
            "Build a small Python FastAPI parking garage occupancy service in app/main.py (and app/__init__.py) "
            "exporting `app = FastAPI()`. Do not build a task manager.\n"
            "Fixed API contract:\n"
            "- POST /configure with JSON {\"capacity\": int} -> HTTP 200 JSON {\"capacity\": int} (resets parked cars)\n"
            "- POST /enter with JSON {\"plate\": str} -> HTTP 200 or 201 JSON {\"plate\": str, \"occupied\": int}; "
            "return HTTP 409 if lot is full or plate is already inside\n"
            "- POST /exit with JSON {\"plate\": str} -> HTTP 200 JSON {\"plate\": str, \"occupied\": int}; "
            "return HTTP 404 if plate is not parked\n"
            "- GET /status -> HTTP 200 JSON {\"capacity\": int, \"occupied\": int, \"available\": int}."
        ),
    ),
    BenchmarkCase(
        case_id="recipe_scaler",
        title="Recipe Ingredient Scaler API",
        test_file="test_recipe_scaler.py",
        prompt=(
            "Build a small Python FastAPI recipe ingredient scaler service in app/main.py (and app/__init__.py) "
            "exporting `app = FastAPI()`. Do not build a task manager.\n"
            "Fixed API contract:\n"
            "- POST /recipes with JSON {\"name\": str, \"servings\": float, "
            "\"ingredients\": [{\"name\": str, \"amount\": float, \"unit\": str}]} -> "
            "HTTP 201 JSON {\"id\": int|str, \"name\": str, \"servings\": float, \"ingredients\": [...]}\n"
            "- GET /recipes/{recipe_id}/scale?servings=N -> HTTP 200 JSON {\"servings\": float, \"ingredients\": "
            "[{\"name\": str, \"amount\": float, \"unit\": str}]} where each amount is scaled by (N / original_servings); "
            "return HTTP 400 or 422 if servings <= 0 and HTTP 404 if recipe_id does not exist."
        ),
    ),
    BenchmarkCase(
        case_id="room_reservations",
        title="Meeting Room Reservation API",
        test_file="test_room_reservations.py",
        prompt=(
            "Build a small Python FastAPI meeting room reservation service in app/main.py (and app/__init__.py) "
            "exporting `app = FastAPI()`. Do not build a task manager.\n"
            "Fixed API contract:\n"
            "- POST /rooms with JSON {\"name\": str} -> HTTP 201 JSON {\"id\": int|str, \"name\": str}\n"
            "- POST /reservations with JSON {\"room_id\": int|str, \"start_hour\": int, \"end_hour\": int, \"organizer\": str} "
            "-> HTTP 201 JSON reservation object; return HTTP 404 if room_id does not exist; "
            "return HTTP 400 or 422 if start_hour >= end_hour; "
            "return HTTP 409 if the time range overlaps an existing reservation in the same room "
            "(adjacent ranges like 10-12 and 12-14 do NOT overlap)\n"
            "- GET /rooms/{room_id}/reservations -> HTTP 200 JSON list of reservations (or {\"reservations\": [...]}); "
            "return HTTP 404 if room_id does not exist."
        ),
    ),
)
