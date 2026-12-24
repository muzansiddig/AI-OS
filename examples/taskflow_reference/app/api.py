"""TaskFlow FastAPI Backend serving REST API (/api/v1/*), OpenAPI docs (/docs), and Frontend (/)."""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.task_app import AuthError, ConflictError, NotFoundError, TaskManagerService, ValidationError

APP_DIR = Path(__file__).resolve().parents[1]
FRONTEND_DIR = APP_DIR / "frontend"
DEFAULT_DB = Path(os.getenv("TASKFLOW_DB_PATH", str(APP_DIR / "data" / "taskflow.db")))

app = FastAPI(
    title="TaskFlow Task Management API",
    version="1.0.0",
    description="Authenticated, owner-isolated local Task Management application backed by SQLite WAL.",
)
service = TaskManagerService(DEFAULT_DB)

if FRONTEND_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


class AuthRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=32)
    password: str = Field(..., min_length=8, max_length=128)


class TaskCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    priority: Literal["low", "medium", "high"] = "medium"
    due_date: str | None = Field(default=None, max_length=10)


class TaskUpdateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    status: Literal["todo", "in_progress", "done"] | None = None
    priority: Literal["low", "medium", "high"] | None = None
    due_date: str | None = Field(default=None, max_length=10)


@app.middleware("http")
async def correlation_middleware(request: Request, call_next):
    req_id = request.headers.get("x-request-id") or f"tf_{uuid.uuid4().hex[:10]}"
    response = await call_next(request)
    response.headers["X-Request-ID"] = req_id
    return response


@app.exception_handler(AuthError)
async def auth_err_handler(_request: Request, exc: AuthError):
    return JSONResponse(status_code=401, content={"error": "unauthorized", "message": str(exc)})


@app.exception_handler(ConflictError)
async def conflict_err_handler(_request: Request, exc: ConflictError):
    return JSONResponse(status_code=409, content={"error": "conflict", "message": str(exc)})


@app.exception_handler(ValidationError)
async def validation_err_handler(_request: Request, exc: ValidationError):
    return JSONResponse(status_code=422, content={"error": "validation_error", "message": str(exc)})


@app.exception_handler(NotFoundError)
async def not_found_err_handler(_request: Request, exc: NotFoundError):
    return JSONResponse(status_code=404, content={"error": "not_found", "message": str(exc)})


@app.exception_handler(Exception)
async def unhandled_err_handler(_request: Request, _exc: Exception):
    return JSONResponse(status_code=500, content={"error": "internal_server_error", "message": "Internal server error."})


def _bearer_token(authorization: str | None = Header(default=None)) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing Authorization: Bearer <token> header.")
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Empty Bearer token.")
    return token


@app.get("/")
def serve_frontend():
    index = FRONTEND_DIR / "index.html"
    if index.is_file():
        return FileResponse(str(index))
    return {"service": "taskflow", "status": "ok"}


@app.get("/health")
def health():
    return {"status": "ok", "service": "taskflow", "schema_version": service.db.schema_version()}


@app.post("/api/v1/auth/register", status_code=status.HTTP_201_CREATED)
def register(body: AuthRequest):
    user = service.register_user(body.username, body.password)
    token = service.login(body.username, body.password)
    return {"user": user, "token": token}


@app.post("/api/v1/auth/login")
def login(body: AuthRequest):
    token = service.login(body.username, body.password)
    user = service.authenticate(token)
    return {"user": user, "token": token}


@app.post("/api/v1/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(token: str = Depends(_bearer_token)):
    service.logout(token)
    return None


@app.get("/api/v1/auth/me")
def me(token: str = Depends(_bearer_token)):
    return {"user": service.authenticate(token)}


@app.get("/api/v1/tasks/summary")
def task_summary(token: str = Depends(_bearer_token)):
    return service.get_summary(token)


@app.get("/api/v1/tasks")
def list_tasks(
    status_filter: str | None = Query(default=None, alias="status"),
    priority: str | None = Query(default=None),
    search: str | None = Query(default=None),
    token: str = Depends(_bearer_token),
):
    return {"tasks": service.list_tasks(token, status=status_filter, priority=priority, search=search)}


@app.post("/api/v1/tasks", status_code=status.HTTP_201_CREATED)
def create_task(body: TaskCreateRequest, token: str = Depends(_bearer_token)):
    return service.create_task(token, body.title, body.description, priority=body.priority, due_date=body.due_date)


@app.get("/api/v1/tasks/{task_id}")
def get_task(task_id: int, token: str = Depends(_bearer_token)):
    return service.get_task(token, task_id)


@app.patch("/api/v1/tasks/{task_id}")
def update_task(task_id: int, body: TaskUpdateRequest, token: str = Depends(_bearer_token)):
    return service.update_task(
        token,
        task_id,
        title=body.title,
        description=body.description,
        status=body.status,
        priority=body.priority,
        due_date=body.due_date,
    )


@app.delete("/api/v1/tasks/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_task(task_id: int, token: str = Depends(_bearer_token)):
    service.delete_task(token, task_id)
    return None
