"""FastAPI HTTP API for TaskFlow (prefix=/api/v1)."""
from __future__ import annotations
from pathlib import Path
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field
from app.task_app import AuthError, NotFoundError, TaskManagerService

app = FastAPI(title="TaskFlow API", version="1.0.0")
service = TaskManagerService(Path(__file__).resolve().parents[1] / "data" / "taskflow.db")

class AuthBody(BaseModel):
    username: str = Field(..., min_length=2, max_length=64)
    password: str = Field(..., min_length=6, max_length=128)

class TaskBody(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)

class TaskPatch(BaseModel):
    title: str | None = None
    status: str | None = None

def _token(authorization: str | None = Header(default=None)) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    return authorization.split(" ", 1)[1].strip()

@app.get("/health")
def health():
    return {"status": "ok", "api_prefix": "/api/v1"}

@app.post("/api/v1/auth/register", status_code=201)
def register(body: AuthBody):
    try:
        return service.register_user(body.username, body.password)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

@app.post("/api/v1/auth/login")
def login(body: AuthBody):
    try:
        return {"token": service.login(body.username, body.password)}
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

@app.get("/api/v1/tasks")
def list_tasks(tok: str = Depends(_token)):
    try:
        return {"tasks": service.list_tasks(tok)}
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

@app.post("/api/v1/tasks", status_code=201)
def create_task(body: TaskBody, tok: str = Depends(_token)):
    try:
        return service.create_task(tok, body.title, body.description)
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

@app.patch("/api/v1/tasks/{task_id}")
def update_task(task_id: int, body: TaskPatch, tok: str = Depends(_token)):
    try:
        return service.update_task(tok, task_id, title=body.title, status=body.status)
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

@app.delete("/api/v1/tasks/{task_id}", status_code=204)
def delete_task(task_id: int, tok: str = Depends(_token)):
    try:
        service.delete_task(tok, task_id)
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
