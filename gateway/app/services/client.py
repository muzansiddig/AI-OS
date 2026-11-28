"""Pooled async HTTP client for internal agent services and local Ollama with auth headers."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from app.config import settings
from app.core.logger import request_id_var, trace_id_var
from app.orchestration.model_scheduler import model_scheduler
from app.schemas.errors import sanitize_error_message
from app.security.auth import auth_manager


class Client:
    """Reusable HTTPX client with connection pooling, internal auth headers, and bounded inference concurrency."""

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            limits = httpx.Limits(max_connections=20, max_keepalive_connections=10)
            self._client = httpx.AsyncClient(limits=limits)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    def _internal_headers(
        self,
        request_id: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, str]:
        rid = request_id or request_id_var.get()
        headers = {
            "X-AI-OS-Internal-Token": auth_manager.internal_token,
            "X-Request-ID": rid,
        }
        cur_trace = trace_id_var.get()
        if cur_trace and cur_trace != "-":
            headers["X-Trace-ID"] = cur_trace
        if extra_headers:
            for k, v in extra_headers.items():
                if v is not None and str(v).strip():
                    headers[str(k)] = str(v)
        return headers

    async def check_health(self, service_url: str, timeout: float | None = None) -> dict[str, Any]:
        base = service_url if service_url.startswith(("http://", "https://")) else f"http://{service_url}"
        url = f"{base.rstrip('/')}/health"
        eff_timeout = timeout or settings.health_check_timeout
        t0 = time.monotonic()

        try:
            http = self._get_client()
            response = await http.get(url, headers=self._internal_headers(), timeout=eff_timeout)
            duration_ms = round((time.monotonic() - t0) * 1000.0, 2)
            if response.status_code == 200:
                try:
                    data = response.json()
                except Exception:
                    data = {"raw": response.text[:500]}
                return {"healthy": True, "data": data, "url": url, "latency_ms": duration_ms}
            return {
                "healthy": False,
                "error": f"http_{response.status_code}",
                "message": f"Service returned HTTP {response.status_code}",
                "url": url,
                "latency_ms": duration_ms,
            }
        except httpx.ConnectError:
            return {
                "healthy": False,
                "error": "service_unavailable",
                "message": f"Cannot connect to service at {url}",
                "url": url,
            }
        except httpx.TimeoutException:
            return {
                "healthy": False,
                "error": "timeout",
                "message": f"Health check timed out after {eff_timeout}s",
                "url": url,
            }
        except Exception as exc:
            return {
                "healthy": False,
                "error": "client_error",
                "message": sanitize_error_message(str(exc)),
                "url": url,
            }

    async def chat(
        self,
        service: str,
        payload: dict[str, Any],
        timeout: float | None = None,
        request_id: str | None = None,
        trace_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        base = service if service.startswith(("http://", "https://")) else f"http://{service}"
        url = f"{base.rstrip('/')}/chat"
        eff_timeout = timeout or settings.default_http_timeout
        t0 = time.monotonic()

        try:
            http = self._get_client()
            response = await http.post(
                url,
                json=payload,
                headers=self._internal_headers(request_id, extra_headers=trace_headers),
                timeout=eff_timeout,
            )
            duration_ms = round((time.monotonic() - t0) * 1000.0, 2)
            try:
                data = response.json()
            except Exception:
                data = {"raw": response.text[:2000]}

            # Never propagate raw tracebacks from downstream services
            if isinstance(data, dict) and "detail" in data and "Traceback" in str(data["detail"]):
                data = {k: v for k, v in data.items() if k != "detail"}

            is_ok = response.is_success and not (
                isinstance(data, dict) and data.get("success") is False
            )
            return {
                "status_code": response.status_code,
                "success": is_ok,
                "data": data,
                "error": None if is_ok else (data.get("error") if isinstance(data, dict) else f"http_{response.status_code}"),
                "message": None if is_ok else sanitize_error_message(str(data.get("message") if isinstance(data, dict) else f"Upstream HTTP {response.status_code}")),
                "url": url,
                "duration_ms": duration_ms,
            }
        except httpx.ConnectError:
            return {
                "success": False,
                "status_code": 503,
                "error": "service_unavailable",
                "message": f"Agent service is unavailable at {url}",
                "url": url,
                "duration_ms": round((time.monotonic() - t0) * 1000.0, 2),
            }
        except httpx.TimeoutException:
            return {
                "success": False,
                "status_code": 504,
                "error": "timeout",
                "message": f"Agent service timed out after {eff_timeout}s",
                "url": url,
                "duration_ms": round((time.monotonic() - t0) * 1000.0, 2),
            }
        except Exception as exc:
            return {
                "success": False,
                "status_code": 502,
                "error": "upstream_client_error",
                "message": sanitize_error_message(str(exc)),
                "url": url,
                "duration_ms": round((time.monotonic() - t0) * 1000.0, 2),
            }

    async def direct_ollama_chat(
        self,
        prompt: str,
        history: list[dict[str, Any]] | None = None,
        system_prompt: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Direct safe conversational inference via local Ollama (no tool/agent execution)."""
        url = f"{settings.ollama_base_url}/api/chat"
        eff_timeout = timeout or settings.ollama_timeout
        messages: list[dict[str, str]] = [
            {
                "role": "system",
                "content": system_prompt
                or (
                    "You are AI-OS, a helpful local-first assistant. "
                    "Answer the user's question directly, concisely, and accurately. "
                    "You are in direct-conversation mode and cannot execute system tools."
                ),
            }
        ]
        for msg in (history or [])[-6:]:
            role = msg.get("role", "user")
            if role not in {"user", "assistant"}:
                continue
            content = msg.get("content", "")
            text = content.get("prompt") or content.get("response") or str(content) if isinstance(content, dict) else str(content)
            messages.append({"role": role, "content": text[:1500]})
        messages.append({"role": "user", "content": prompt[:4000]})

        payload = {
            "model": settings.raw_ollama_model,
            "messages": messages,
            "stream": False,
            "options": {
                "num_predict": settings.max_output_tokens,
                "temperature": 0.3,
            },
        }
        t0 = time.monotonic()
        # Share the single centralized ModelScheduler concurrency slot & telemetry
        acquired = await asyncio.to_thread(model_scheduler.acquire_slot, min(10.0, eff_timeout))
        if not acquired:
            return {
                "success": False,
                "error": "scheduler_busy",
                "message": "Local model scheduler is busy; retry shortly.",
                "duration_ms": round((time.monotonic() - t0) * 1000.0, 2),
            }
        call_ok = False
        duration_ms = 0.0
        prompt_tokens = 0
        completion_tokens = 0
        error_class: str | None = None
        try:
            http = self._get_client()
            resp = await http.post(url, json=payload, timeout=eff_timeout)
            duration_ms = round((time.monotonic() - t0) * 1000.0, 2)
            if resp.status_code == 200:
                body = resp.json()
                text = (body.get("message") or {}).get("content", "").strip()
                prompt_tokens = int(body.get("prompt_eval_count") or 0)
                completion_tokens = int(body.get("eval_count") or 0)
                call_ok = True
                return {
                    "success": True,
                    "response": text,
                    "model": settings.default_model,
                    "duration_ms": duration_ms,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                }
            error_class = "rate_limit" if resp.status_code == 429 else "http_error"
            return {
                "success": False,
                "error": f"ollama_http_{resp.status_code}",
                "message": f"Local Ollama returned HTTP {resp.status_code}",
                "duration_ms": duration_ms,
            }
        except httpx.TimeoutException:
            duration_ms = round((time.monotonic() - t0) * 1000.0, 2)
            error_class = "timeout"
            return {
                "success": False,
                "error": "ollama_unavailable",
                "message": "Local Ollama request timed out at " + settings.ollama_base_url,
                "duration_ms": duration_ms,
            }
        except httpx.ConnectError:
            duration_ms = round((time.monotonic() - t0) * 1000.0, 2)
            error_class = "unavailable"
            return {
                "success": False,
                "error": "ollama_unavailable",
                "message": "Local Ollama service is not reachable at " + settings.ollama_base_url,
                "duration_ms": duration_ms,
            }
        except Exception as exc:
            duration_ms = round((time.monotonic() - t0) * 1000.0, 2)
            error_class = "client_error"
            return {
                "success": False,
                "error": "ollama_client_error",
                "message": sanitize_error_message(str(exc)),
                "duration_ms": duration_ms,
            }
        finally:
            model_scheduler.release_slot(
                duration_ms=duration_ms,
                succeeded=call_ok,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                error_class=error_class,
            )

    async def check_ollama_health(self) -> dict[str, Any]:
        url = f"{settings.ollama_base_url}/api/tags"
        try:
            http = self._get_client()
            resp = await http.get(url, timeout=2.0)
            if resp.status_code == 200:
                models = [m.get("name") for m in resp.json().get("models", []) if isinstance(m, dict)]
                return {"connected": True, "url": settings.ollama_base_url, "models": models}
            return {"connected": False, "url": settings.ollama_base_url, "error": f"http_{resp.status_code}"}
        except Exception:
            return {"connected": False, "url": settings.ollama_base_url, "error": "unreachable"}


client = Client()
