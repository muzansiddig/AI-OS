"""Supervisor facade delegating safely to the AI-OS V2 Orchestrator state machine."""

from __future__ import annotations

from typing import Any

from app.orchestration.orchestrator import orchestrator
from app.security.auth import DEFAULT_SCOPES, Principal


class Supervisor:
    """Thin compatibility layer over the durable Orchestrator state machine."""

    async def execute(
        self,
        prompt: str,
        session_id: str | None = None,
        request_context: dict[str, Any] | None = None,
        principal: Principal | None = None,
        request_id: str | None = None,
        use_persistent_memory: bool = False,
    ) -> dict[str, Any]:
        caller = principal or Principal(
            owner_id="local_user",
            scopes=DEFAULT_SCOPES,
            token_fingerprint="internal",
        )
        return await orchestrator.execute_async(
            principal=caller,
            prompt=prompt,
            session_id=session_id,
            request_context=request_context,
            request_id=request_id,
            use_persistent_memory=use_persistent_memory,
        )


supervisor = Supervisor()
