"""Centralized configuration for the AI-OS Gateway."""

from __future__ import annotations

import os
import secrets
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[2]
ENV_PATH = ROOT_DIR / ".env"
if ENV_PATH.exists():
    load_dotenv(dotenv_path=ENV_PATH)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, minimum: int = 1, maximum: int | None = None) -> int:
    raw = os.getenv(name)
    try:
        value = int(raw) if raw is not None else default
    except ValueError:
        value = default
    if value < minimum:
        value = minimum
    if maximum is not None and value > maximum:
        value = maximum
    return value


def _env_float(name: str, default: float, minimum: float = 0.1) -> float:
    raw = os.getenv(name)
    try:
        value = float(raw) if raw is not None else default
    except ValueError:
        value = default
    return max(minimum, value)


class GatewaySettings:
    """Validated runtime configuration for the AI-OS Gateway."""

    def __init__(self) -> None:
        self.reload()

    def reload(self) -> None:
        self.ollama_base_url: str = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")

        # Optional cloud OpenAI-compatible / Gemini LLM provider (enables live chat on Vercel/cloud without local Ollama)
        explicit_key = (os.getenv("AI_OS_LLM_API_KEY") or "").strip()
        openai_key = (os.getenv("OPENAI_API_KEY") or "").strip()
        gemini_key = (os.getenv("GEMINI_API_KEY") or "").strip()
        self.llm_api_key: str | None = explicit_key or gemini_key or openai_key or None
        if (os.getenv("AI_OS_LLM_BASE_URL") or "").strip():
            self.llm_base_url: str = os.getenv("AI_OS_LLM_BASE_URL", "").strip().rstrip("/")
        elif gemini_key and not explicit_key and not openai_key:
            self.llm_base_url = "https://generativelanguage.googleapis.com/v1beta/openai"
        else:
            self.llm_base_url = "https://api.openai.com/v1"
        default_cloud_model = "gemini-3.5-flash-lite" if "generativelanguage.googleapis.com" in self.llm_base_url else "gpt-4o-mini"
        self.llm_model: str = (os.getenv("AI_OS_LLM_MODEL") or default_cloud_model).strip()

        base_model = os.getenv("OLLAMA_MODEL", os.getenv("DEFAULT_MODEL", "qwen3:8b")).strip()
        if not base_model.startswith("ollama/"):
            self.default_model: str = f"ollama/{base_model}"
        else:
            self.default_model: str = base_model

        # Tiered & role-specific local models (centralized; never hardcoded across modules)
        fast_raw = os.getenv("AI_OS_FAST_MODEL", base_model).strip()
        self.fast_model: str = fast_raw if fast_raw.startswith("ollama/") else f"ollama/{fast_raw}"
        reasoning_raw = os.getenv("AI_OS_REASONING_MODEL", base_model).strip()
        self.reasoning_model: str = (
            reasoning_raw if reasoning_raw.startswith("ollama/") else f"ollama/{reasoning_raw}"
        )
        cls_raw = os.getenv("AI_OS_CLASSIFIER_MODEL", fast_raw).strip()
        self.classifier_model: str = cls_raw if cls_raw.startswith("ollama/") else f"ollama/{cls_raw}"
        plan_raw = os.getenv("AI_OS_PLANNER_MODEL", reasoning_raw).strip()
        self.planner_model: str = plan_raw if plan_raw.startswith("ollama/") else f"ollama/{plan_raw}"
        agent_raw = os.getenv("AI_OS_AGENT_MODEL", base_model).strip()
        self.agent_model: str = agent_raw if agent_raw.startswith("ollama/") else f"ollama/{agent_raw}"
        sum_raw = os.getenv("AI_OS_SUMMARIZER_MODEL", fast_raw).strip()
        self.summarizer_model: str = sum_raw if sum_raw.startswith("ollama/") else f"ollama/{sum_raw}"
        vision_raw = os.getenv("AI_OS_VISION_MODEL", "moondream").strip()
        self.vision_model: str = vision_raw if vision_raw.startswith("ollama/") else f"ollama/{vision_raw}"
        self.hybrid_intent_llm_enabled: bool = _env_bool("AI_OS_HYBRID_INTENT_LLM", default=False)

        # Computer Use Engine settings (resource-adaptive for 16 GB RAM / 2 GB VRAM hosts)
        self.computer_use_mode: str = os.getenv("AI_OS_COMPUTER_USE_MODE", "auto").strip().lower()
        self.computer_use_max_image_width: int = _env_int("AI_OS_CU_MAX_IMAGE_WIDTH", 1280, minimum=320, maximum=3840)
        self.computer_use_ocr_cache_size: int = _env_int("AI_OS_CU_OCR_CACHE_SIZE", 64, minimum=4, maximum=512)
        self.computer_use_min_free_ram_gb: float = _env_float("AI_OS_CU_MIN_FREE_RAM_GB", 2.0, minimum=0.25)
        self.computer_use_min_free_vram_mb: float = _env_float("AI_OS_CU_MIN_FREE_VRAM_MB", 512.0, minimum=0.0)
        self.computer_use_browser_channel: str = os.getenv("AI_OS_CU_BROWSER_CHANNEL", "chrome").strip().lower()
        self.computer_use_headless: bool = _env_bool("AI_OS_CU_HEADLESS", default=False)

        self.gateway_host: str = os.getenv("GATEWAY_HOST", "127.0.0.1")
        self.gateway_port: int = _env_int("GATEWAY_PORT", 8000, minimum=1, maximum=65535)
        self.openinterpreter_port: int = _env_int("OPENINTERPRETER_PORT", 8101, minimum=1, maximum=65535)
        self.browser_use_port: int = _env_int("BROWSER_USE_PORT", 8102, minimum=1, maximum=65535)
        self.openhands_port: int = _env_int("OPENHANDS_PORT", 8103, minimum=1, maximum=65535)
        self.crewai_port: int = _env_int("CREWAI_PORT", 8104, minimum=1, maximum=65535)
        self.autogpt_port: int = _env_int("AUTOGPT_PORT", 8105, minimum=1, maximum=65535)

        self.default_http_timeout: float = _env_float("DEFAULT_HTTP_TIMEOUT", 120.0, minimum=1.0)
        self.health_check_timeout: float = _env_float("HEALTH_CHECK_TIMEOUT", 3.0, minimum=0.5)
        self.ollama_timeout: float = _env_float("OLLAMA_TIMEOUT", 60.0, minimum=1.0)

        # Security & authentication (never hardcoded)
        self.api_key: str | None = os.getenv("AI_OS_API_KEY") or None
        self.api_keys_raw: str | None = os.getenv("AI_OS_API_KEYS") or None
        self.internal_service_token: str = (
            os.getenv("AI_OS_INTERNAL_TOKEN") or secrets.token_urlsafe(32)
        )
        self.require_auth: bool = _env_bool("AI_OS_REQUIRE_AUTH", default=True)
        self.max_request_body_bytes: int = _env_int(
            "AI_OS_MAX_REQUEST_BYTES", 1_048_576, minimum=1024, maximum=10_485_760
        )
        self.rate_limit_rpm: int = _env_int("AI_OS_RATE_LIMIT_RPM", 60, minimum=1, maximum=10_000)

        # Execution security: DockerSandboxRunner is unconditionally fail-closed.
        # `AI_OS_SANDBOX_MODE` is informational for /config/safe; `AI_OS_ALLOW_UNRESTRICTED_EXECUTION` cannot disable Docker isolation.
        self.sandbox_mode: str = os.getenv("AI_OS_SANDBOX_MODE", "docker").strip().lower()
        self.sandbox_image: str = os.getenv("AI_OS_SANDBOX_IMAGE", "ai-os-sandbox:latest").strip() or "ai-os-sandbox:latest"
        self.allow_unrestricted_execution: bool = _env_bool(
            "AI_OS_ALLOW_UNRESTRICTED_EXECUTION", default=False
        )

        # Scoped network allowlist & resource bounds (internal hosts denied by default)
        self.allowed_network_domains: frozenset[str] = frozenset(
            d.strip().lower()
            for d in os.getenv("AI_OS_ALLOWED_NETWORK_DOMAINS", "").split(",")
            if d.strip()
        )
        self.allowed_network_endpoints: frozenset[str] = frozenset(
            e.strip()
            for e in os.getenv("AI_OS_ALLOWED_NETWORK_ENDPOINTS", "").split(",")
            if e.strip()
        )
        self.allow_internal_hosts: frozenset[str] = frozenset(
            h.strip().lower()
            for h in os.getenv("AI_OS_ALLOW_INTERNAL_HOSTS", "").split(",")
            if h.strip()
        )
        self.network_max_requests: int = _env_int("AI_OS_NETWORK_MAX_REQUESTS", 10, minimum=1, maximum=50)
        self.network_max_redirects: int = _env_int("AI_OS_NETWORK_MAX_REDIRECTS", 3, minimum=0, maximum=5)
        self.network_max_response_bytes: int = _env_int(
            "AI_OS_NETWORK_MAX_BYTES", 131_072, minimum=1024, maximum=1_048_576
        )
        self.network_timeout_seconds: float = _env_float("AI_OS_NETWORK_TIMEOUT_SECONDS", 8.0, minimum=0.5)
        self.network_max_retries: int = _env_int("AI_OS_NETWORK_MAX_RETRIES", 1, minimum=0, maximum=3)

        # Internal runtime data directory kept strictly OUTSIDE user workspace/ (P0.2)
        # On Vercel serverless functions, /var/task is read-only so default to /tmp/ai_os_runtime
        default_runtime_dir = (
            "/tmp/ai_os_runtime" if os.getenv("VERCEL") else str(ROOT_DIR / "runtime_data")
        )
        self.runtime_data_dir: Path = Path(
            os.getenv("AI_OS_RUNTIME_DATA_DIR", default_runtime_dir)
        ).resolve()

        # Memory & persistence (default DB relocated outside workspace/ so workspace tools cannot read it)
        default_db = self.runtime_data_dir / "ai_os.db"
        self.db_path: Path = Path(os.getenv("AI_OS_DB_PATH", str(default_db))).resolve()
        self.persistent_memory_enabled: bool = _env_bool(
            "AI_OS_PERSISTENT_MEMORY_ENABLED", default=False
        )
        self.memory_ttl_seconds: int = _env_int(
            "AI_OS_MEMORY_TTL_SECONDS", 7 * 24 * 3600, minimum=60
        )
        self.max_session_messages: int = _env_int("AI_OS_MAX_SESSION_MESSAGES", 40, minimum=4, maximum=500)
        self.max_context_chars: int = _env_int("AI_OS_MAX_CONTEXT_CHARS", 12_000, minimum=512, maximum=100_000)

        # Local resource efficiency (tuned for 16 GB RAM / 2 GB VRAM)
        self.max_inference_concurrency: int = _env_int(
            "AI_OS_MAX_INFERENCE_CONCURRENCY", 1, minimum=1, maximum=8
        )
        self.max_agent_concurrency: int = _env_int(
            "AI_OS_MAX_AGENT_CONCURRENCY", 1, minimum=1, maximum=8
        )
        self.max_output_tokens: int = _env_int("AI_OS_MAX_OUTPUT_TOKENS", 1024, minimum=64, maximum=8192)
        self.max_plan_steps: int = _env_int("AI_OS_MAX_PLAN_STEPS", 8, minimum=1, maximum=20)
        self.max_plan_depth: int = _env_int("AI_OS_MAX_PLAN_DEPTH", 6, minimum=1, maximum=12)
        self.max_concurrent_steps: int = _env_int(
            "AI_OS_MAX_CONCURRENT_STEPS",
            max(1, self.max_agent_concurrency),
            minimum=1,
            maximum=8,
        )
        self.max_task_timeout_seconds: float = _env_float(
            "AI_OS_MAX_TASK_TIMEOUT", 300.0, minimum=5.0
        )

    def get_service_model(self, service_name: str) -> str:
        env_key = f"{service_name.upper().replace('-', '_')}_MODEL"
        service_model = os.getenv(env_key)
        if service_model:
            if not service_model.startswith("ollama/"):
                return f"ollama/{service_model}"
            return service_model
        return self.default_model

    @property
    def raw_ollama_model(self) -> str:
        return self.default_model.removeprefix("ollama/")


settings = GatewaySettings()
