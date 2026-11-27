"""Genuine multi-role collaborative pipeline (Researcher -> Planner/Analyst -> Independent Reviewer).

Fixes F-06: previously created a Crew with 1 single Agent and allow_delegation=False.
Now coordinates 3 distinct specialized roles exchanging structured JSON artifacts.
Uses CrewAI SDK when installed, or falls back transparently to a structured 3-role Ollama
pipeline (honestly reporting the active execution_engine in /capabilities and response metadata).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Callable

import httpx
from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

env_path = REPO_ROOT / ".env"
if env_path.exists():
    load_dotenv(dotenv_path=env_path)

from services.common.service_runtime import ServiceExecutionError, ServiceRuntimeGuard

try:
    from crewai import Agent, Crew, LLM, Process, Task
    _SDK_AVAILABLE = True
except Exception:
    Agent = Crew = LLM = Process = Task = None  # type: ignore[assignment]
    _SDK_AVAILABLE = False

RoleCaller = Callable[[str, str], str]


class CrewAIAdapter:
    """Multi-role collaborative workflow service with structured inter-agent artifact handoffs."""

    def __init__(self, role_caller: RoleCaller | None = None) -> None:
        self.ollama_base_url = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
        self.model = os.getenv("CREWAI_MODEL", os.getenv("OLLAMA_MODEL", "ollama/qwen3:8b"))
        self.sdk_available = _SDK_AVAILABLE
        self._role_caller = role_caller or self._call_ollama_role
        self.guard = ServiceRuntimeGuard(
            service_name="crewai",
            default_workspace=(REPO_ROOT / "workspace" / "projects"),
            max_concurrency=max(1, int(os.getenv("CREWAI_MAX_CONCURRENCY", 1))),
        )

    def capabilities(self) -> dict[str, Any]:
        return {
            "service": "crewai",
            "version": "2.0.0",
            "roles": ["researcher", "planner_analyst", "independent_reviewer"],
            "capabilities": ["multi_agent_collaboration", "structured_review", "research_synthesis"],
            "execution_engine": "crewai_sdk" if self.sdk_available else "ollama_multi_role_pipeline",
            "risk_level": "low",
            "supports_cancellation": True,
            "sdk_available": self.sdk_available,
            "limitations": (
                "Uses CrewAI sequential 3-agent Crew."
                if self.sdk_available
                else "CrewAI SDK not installed; executes genuine 3-role structured Ollama pipeline."
            ),
        }

    def _call_ollama_role(self, system_prompt: str, user_input: str) -> str:
        raw_model = self.model.removeprefix("ollama/")
        url = f"{self.ollama_base_url}/api/chat"
        payload = {
            "model": raw_model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_input[:6000]},
            ],
            "stream": False,
            "options": {"num_predict": 768, "temperature": 0.25},
        }
        try:
            resp = httpx.post(url, json=payload, timeout=90.0)
            if resp.status_code != 200:
                raise ServiceExecutionError("ollama_api_error", f"Ollama returned HTTP {resp.status_code}", 502)
            return (resp.json().get("message") or {}).get("content", "").strip()
        except ServiceExecutionError:
            raise
        except httpx.TimeoutException as exc:
            raise ServiceExecutionError("ollama_timeout", "Local Ollama timed out.", 504) from exc
        except httpx.ConnectError as exc:
            raise ServiceExecutionError("ollama_unavailable", "Local Ollama is unreachable.", 503) from exc

    def chat(
        self,
        prompt: str,
        context: dict[str, Any] | None = None,
        artifacts: list[Any] | None = None,
        workspace: str | None = None,
        previous_results: dict[str, Any] | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        target_workspace = self.guard.resolve_jailed_workspace(workspace, allow_repo_root=False)
        tid, cancel_event = self.guard.acquire_task(task_id)

        try:
            role_artifacts: list[dict[str, Any]] = []

            if self.sdk_available and self._role_caller == self._call_ollama_role:
                final_text, role_artifacts = self._run_crewai_sdk(prompt)
                engine_used = "crewai_sdk"
            else:
                final_text, role_artifacts = self._run_structured_three_role_pipeline(prompt, cancel_event)
                engine_used = "ollama_multi_role_pipeline"

            return {
                "success": True,
                "service": "crewai",
                "status": "completed",
                "task_id": tid,
                "model": self.model,
                "workspace": str(target_workspace),
                "result": {
                    "final_output": final_text,
                    "role_artifacts": role_artifacts,
                    "roles_executed": [a["role"] for a in role_artifacts],
                },
                "artifacts": artifacts or [],
                "metadata": {"execution_engine": engine_used, "agent_count": len(role_artifacts)},
            }
        except ServiceExecutionError:
            raise
        except Exception as exc:
            raise ServiceExecutionError(
                "crewai_execution_error",
                f"Multi-agent collaboration failed: {str(exc)[:200]}",
                502,
            ) from exc
        finally:
            self.guard.release_task(tid)

    def _run_structured_three_role_pipeline(
        self, prompt: str, cancel_event
    ) -> tuple[str, list[dict[str, Any]]]:
        role_artifacts: list[dict[str, Any]] = []

        # Role 1: Researcher
        research_out = self._role_caller(
            "You are the Research Agent. Gather key facts, constraints, edge cases, and evidence for the task. Be concise and structured.",
            f"Task:\n{prompt}",
        )
        role_artifacts.append({"role": "researcher", "artifact_type": "evidence_brief", "content": research_out})
        if cancel_event.is_set():
            raise ServiceExecutionError("cancelled", "Task cancelled after researcher stage.", 499)

        # Role 2: Planner / Analyst (consumes Researcher's structured artifact)
        plan_out = self._role_caller(
            "You are the Planning & Architecture Agent. Using the Research Brief, produce a concrete actionable plan with clear tradeoffs.",
            f"Original Task:\n{prompt}\n\nResearcher Evidence Brief:\n{research_out}",
        )
        role_artifacts.append({"role": "planner_analyst", "artifact_type": "execution_plan", "content": plan_out})
        if cancel_event.is_set():
            raise ServiceExecutionError("cancelled", "Task cancelled after planner stage.", 499)

        # Role 3: Independent Reviewer (critiques plan and produces verified final synthesis)
        review_out = self._role_caller(
            "You are the Independent Review Agent. Critique the plan for flaws, missing edge cases, or security risks, then output the verified final recommendation.",
            f"Original Task:\n{prompt}\n\nResearcher Brief:\n{research_out}\n\nProposed Plan:\n{plan_out}",
        )
        role_artifacts.append({"role": "independent_reviewer", "artifact_type": "review_verdict", "content": review_out})
        return review_out, role_artifacts

    def _run_crewai_sdk(self, prompt: str) -> tuple[str, list[dict[str, Any]]]:
        llm = LLM(model=self.model, base_url=self.ollama_base_url)
        researcher = Agent(
            role="Research Agent",
            goal="Gather key facts, constraints, and evidence.",
            backstory="Specialist in structured technical research.",
            llm=llm,
            verbose=False,
            allow_delegation=False,
        )
        planner = Agent(
            role="Planning & Analysis Agent",
            goal="Synthesize evidence into a concrete structured plan.",
            backstory="Principal architect focused on minimal, reliable designs.",
            llm=llm,
            verbose=False,
            allow_delegation=False,
        )
        reviewer = Agent(
            role="Independent Review Agent",
            goal="Verify completeness, identify risks, and deliver the final answer.",
            backstory="Strict security and quality reviewer.",
            llm=llm,
            verbose=False,
            allow_delegation=False,
        )
        t1 = Task(description=f"Research key requirements and constraints for: {prompt}", expected_output="Structured evidence brief.", agent=researcher)
        t2 = Task(description="Create an actionable plan based on the research brief.", expected_output="Structured implementation/action plan.", agent=planner, context=[t1])
        t3 = Task(description="Independently review the plan for defects and produce the final verified answer.", expected_output="Reviewed final recommendation.", agent=reviewer, context=[t1, t2])
        crew = Crew(agents=[researcher, planner, reviewer], tasks=[t1, t2, t3], process=Process.sequential, verbose=False)
        result = crew.kickoff()
        artifacts = [
            {"role": "researcher", "artifact_type": "evidence_brief", "content": str(t1.output)},
            {"role": "planner_analyst", "artifact_type": "execution_plan", "content": str(t2.output)},
            {"role": "independent_reviewer", "artifact_type": "review_verdict", "content": str(result)},
        ]
        return str(result), artifacts


adapter = CrewAIAdapter()
