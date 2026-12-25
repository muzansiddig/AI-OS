"""Milestone 1 tests: ModelCapabilityRegistry, ResourceManager, and enhanced ModelScheduler."""

from __future__ import annotations

import threading
import time
from typing import Any

import httpx

from app.computer_use.models.registry import ModelCapabilityRegistry
from app.computer_use.models.resource_manager import ResourceManager
from app.computer_use.schemas import HardwareSnapshot, ModelCapabilityEntry, OperatingMode
from app.orchestration.model_scheduler import ModelScheduler


def test_model_capability_registry_separates_ocr_vision_and_reasoning() -> None:
    reg = ModelCapabilityRegistry(ollama_base_url="http://127.0.0.1:11434")
    # Mark a reasoning model and a compact vision model as installed
    q3b = reg.get("qwen2.5:3b")
    assert q3b is not None
    q3b.installed = True
    q8b = reg.get("qwen3:8b")
    assert q8b is not None
    q8b.installed = True
    vlm = reg.get("moondream")
    assert vlm is not None
    vlm.installed = True

    # On constrained 3.0 GB RAM / 2.0 GB VRAM, reasoning task picks qwen2.5:3b (not 6.5 GB qwen3:8b)
    picked_plan = reg.select_best_model(
        task="planning",
        available_ram_gb=3.0,
        available_vram_gb=2.0,
        require_tool_calling=True,
    )
    assert picked_plan is not None
    assert picked_plan.model_name == "qwen2.5:3b"

    # Vision grounding strictly selects a vision-capable model, never a text-only LLM
    picked_vis = reg.select_best_model(
        task="visual_grounding",
        available_ram_gb=3.0,
        available_vram_gb=2.0,
        require_vision=True,
    )
    assert picked_vis is not None
    assert picked_vis.model_name == "moondream"
    assert picked_vis.vision_support is True

    # Recording real measurements updates registry without fabricating other fields
    reg.record_measurement("qwen2.5:3b", tokens_per_sec=28.4, latency_ms=420.5, benchmark_key="json_valid_rate", benchmark_value=0.92)
    refreshed = reg.get("qwen2.5:3b")
    assert refreshed is not None
    assert refreshed.measured_tokens_per_sec == 28.4
    assert refreshed.measured_latency_ms == 420.5
    assert refreshed.benchmark_results["json_valid_rate"] == 0.92


def test_resource_manager_real_hardware_probe_and_degraded_modes() -> None:
    reg = ModelCapabilityRegistry()
    rm = ResourceManager(
        registry=reg,
        gpu_probe=lambda: ("NVIDIA GeForce MX450", 2048.0, 726.0),
        display_probe=lambda: True,
    )

    # Real psutil snapshot returns positive CPU/RAM metrics
    live_snap = rm.snapshot(refresh_gpu=True)
    assert live_snap.ram_total_gb > 0
    assert live_snap.cpu_cores_logical >= 1
    assert live_snap.gpu_name == "NVIDIA GeForce MX450"
    assert live_snap.vram_total_mb == 2048.0

    # Without an installed Ollama VLM, auto mode degrades gracefully to LIGHTWEIGHT_LOCAL
    low_hw = HardwareSnapshot(
        timestamp=time.time(),
        cpu_cores_physical=4,
        cpu_cores_logical=8,
        cpu_percent=22.0,
        ram_total_gb=15.77,
        ram_available_gb=1.2,
        ram_used_percent=92.4,
        gpu_name="NVIDIA GeForce MX450",
        vram_total_mb=2048.0,
        vram_free_mb=726.0,
        has_display=True,
    )
    mode, reason = rm.determine_operating_mode(snap=low_hw, explicit_mode="auto")
    assert mode == OperatingMode.LIGHTWEIGHT_LOCAL
    assert "lightweight_local" in reason.lower()
    assert rm.recommended_image_width(low_hw) <= 960

    # No display forces HEADLESS_SAFE
    headless_hw = HardwareSnapshot(
        timestamp=time.time(),
        cpu_cores_physical=4,
        cpu_cores_logical=8,
        cpu_percent=10.0,
        ram_total_gb=16.0,
        ram_available_gb=8.0,
        ram_used_percent=50.0,
        has_display=False,
    )
    mode_h, _ = rm.determine_operating_mode(snap=headless_hw, explicit_mode="auto")
    assert mode_h == OperatingMode.HEADLESS_SAFE

    # With installed VLM + sufficient RAM, auto mode enables FULL
    reg.register(
        ModelCapabilityEntry(
            model_name="moondream",
            model_type="vision",
            runtime="ollama",
            required_ram_gb=2.2,
            required_vram_gb=1.7,
            supported_tasks=("visual_grounding",),
            vision_support=True,
            installed=True,
        )
    )
    high_hw = HardwareSnapshot(
        timestamp=time.time(),
        cpu_cores_physical=4,
        cpu_cores_logical=8,
        cpu_percent=15.0,
        ram_total_gb=16.0,
        ram_available_gb=6.0,
        ram_used_percent=62.5,
        gpu_name="NVIDIA GeForce MX450",
        vram_total_mb=2048.0,
        vram_free_mb=1500.0,
        has_display=True,
    )
    mode_f, _ = rm.determine_operating_mode(snap=high_hw, explicit_mode="auto")
    assert mode_f == OperatingMode.FULL

    # Model fit check refuses 6.5 GB qwen3:8b when only 1.2 GB RAM is free
    fits_big, msg_big, _ = rm.can_fit_model("qwen3:8b", snap=low_hw)
    assert fits_big is False
    assert "Insufficient RAM" in msg_big


def test_resource_manager_unloads_previous_model_on_constrained_host() -> None:
    unloaded: list[str] = []

    class _FakeScheduler:
        def unload_model(self, name: str) -> bool:
            unloaded.append(name)
            return True

    reg = ModelCapabilityRegistry()
    rm = ResourceManager(registry=reg, gpu_probe=lambda: ("MX450", 2048.0, 900.0), display_probe=lambda: True)
    hw = HardwareSnapshot(
        timestamp=time.time(),
        cpu_cores_physical=4,
        cpu_cores_logical=8,
        cpu_percent=20.0,
        ram_total_gb=15.77,
        ram_available_gb=4.0,
        ram_used_percent=74.6,
        gpu_name="MX450",
        vram_total_mb=2048.0,
        vram_free_mb=900.0,
        has_display=True,
    )
    sched = _FakeScheduler()

    r1 = rm.prepare_model_switch("qwen2.5:3b", scheduler=sched, snap=hw)
    assert r1["previous_model_unloaded"] is None
    assert unloaded == []

    r2 = rm.prepare_model_switch("moondream", scheduler=sched, snap=hw)
    assert r2["previous_model_unloaded"] == "qwen2.5:3b"
    assert unloaded == ["qwen2.5:3b"]


def test_model_scheduler_multimodal_images_unload_and_cooperative_cancel(monkeypatch) -> None:
    captured_payloads: list[dict[str, Any]] = []

    class _FakeResp:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"message": {"content": '{"x": 120, "y": 240}'}, "prompt_eval_count": 50, "eval_count": 12}

    def _fake_post(url: str, *, json: dict[str, Any], timeout: float) -> _FakeResp:
        captured_payloads.append({"url": url, "json": json, "timeout": timeout})
        return _FakeResp()

    monkeypatch.setattr(httpx, "post", _fake_post)

    sched = ModelScheduler(max_concurrency=1, ollama_base_url="http://127.0.0.1:11434", default_model="qwen2.5:3b")
    res = sched.generate(
        agent_id="visual_grounder",
        system_prompt="Locate UI target.",
        user_prompt="Find Save button.",
        model_tier="vision",
        images=["iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="],
        json_mode=True,
        keep_alive="2m",
    )
    assert res.success is True
    assert res.source == "ollama"
    assert len(captured_payloads) == 1
    sent = captured_payloads[0]["json"]
    assert sent["messages"][1]["images"][0].startswith("iVBOR")
    assert sent["keep_alive"] == "2m"

    assert sched.unload_model("moondream") is True
    assert captured_payloads[1]["url"].endswith("/api/generate")
    assert captured_payloads[1]["json"]["keep_alive"] == 0

    # Cooperative cancellation wakes immediately while waiting on a busy single slot
    assert sched.acquire_slot(timeout=1.0) is True
    cancel_ev = threading.Event()

    def _trigger_cancel() -> None:
        time.sleep(0.1)
        cancel_ev.set()

    t = threading.Thread(target=_trigger_cancel, daemon=True)
    t.start()
    try:
        t0 = time.monotonic()
        cancelled_res = sched.generate(
            agent_id="queued_caller",
            system_prompt="test",
            user_prompt="test",
            timeout=30.0,
            cancel_event=cancel_ev,
        )
        elapsed = time.monotonic() - t0
        assert cancelled_res.success is False
        assert cancelled_res.error == "cancelled"
        assert elapsed < 2.0
    finally:
        sched.release_slot()
        t.join(timeout=1.0)
