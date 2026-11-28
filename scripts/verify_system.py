"""Architectural & static verification script for AI-OS V2 (fixes D-05)."""

import os
import sys
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

root_path = Path(__file__).resolve().parents[1]
gateway_path = root_path / "gateway"
sys.path.insert(0, str(gateway_path))

from dotenv import load_dotenv

if (root_path / ".env").exists():
    load_dotenv(dotenv_path=root_path / ".env")


def test_config():
    print("=== 1. Checking Centralized Gateway Configuration ===")
    from app.config import settings

    print(f"OLLAMA_BASE_URL: {settings.ollama_base_url}")
    print(f"DEFAULT_MODEL:   {settings.default_model}")
    print(f"SANDBOX_MODE:    {settings.sandbox_mode}")
    assert settings.ollama_base_url.startswith("http")
    assert settings.default_model.startswith("ollama/")
    print("[OK] Configuration passed!")


def test_registry():
    print("\n=== 2. Checking Gateway Service Registry & Ports ===")
    from app.services.registry import service_registry

    expected_ports = {
        "open_interpreter": 8101,
        "browser_use": 8102,
        "openhands": 8103,
        "crewai": 8104,
        "autogpt": 8105,
    }
    for service_name, expected_port in expected_ports.items():
        config = service_registry.get_service(service_name)
        assert config is not None, f"Service '{service_name}' missing from registry"
        assert config.port == expected_port
        print(f"  - {service_name:18s} -> Port {config.port} | Risk: {config.risk_level}")
    print("[OK] Service Registry passed!")


def test_planner():
    print("\n=== 3. Checking Safe Multilingual Planner ===")
    from app.supervisor.planner import planner

    test_cases = [
        ("Hello, how are you?", "general_conversation", []),
        ("مرحبا ما هي عاصمة فرنسا؟", "general_conversation", []),
        ("List the files inside the workspace folder", "file_operations", ["open_interpreter"]),
        ("Browse https://example.com and extract titles", "browser_automation", ["browser_use"]),
        ("Build a FastAPI endpoint code", "coding", ["openhands"]),
        ("Run a multi-agent workflow with a team of agents", "multi_agent_workflow", ["crewai"]),
    ]
    for prompt, expected_intent, expected_services in test_cases:
        plan = planner.plan(prompt)
        print(f"  Prompt: '{prompt}' -> intent={plan['intent']}, services={plan['services']}")
        assert plan["intent"] == expected_intent, f"Expected {expected_intent}, got {plan['intent']}"
        assert plan["services"] == expected_services, f"Expected {expected_services}, got {plan['services']}"
    print("[OK] Safe Planner passed!")


def test_tool_registry():
    print("\n=== 4. Checking Tool Registry ===")
    from app.orchestration.tool_registry import tool_registry

    tools = tool_registry.list_tools()
    assert len(tools) >= 5
    print(f"[OK] Tool Registry exposes {len(tools)} validated tools!")


if __name__ == "__main__":
    test_config()
    test_registry()
    test_planner()
    test_tool_registry()
    print("\n=== ALL ARCHITECTURAL CHECKS PASSED SUCCESSFULLY! ===")
