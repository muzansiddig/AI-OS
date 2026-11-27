"""Reproducible local performance & resource benchmark for AI-OS V2.

Measures actual RAM usage (RSS), routing latency, SQLite WAL throughput, and
orchestrator end-to-end latency on the local machine. Never invents Ollama numbers
when Ollama is unreachable.
"""

from __future__ import annotations

import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gateway"))

from app.artifacts.manager import ArtifactManager
from app.memory.session import MemoryManager
from app.orchestration.orchestrator import Orchestrator
from app.routing.intent_engine import IntentEngine
from app.security.auth import DEFAULT_SCOPES, Principal
from app.security.policy import PolicyEngine
from app.services.dispatcher import Dispatcher
from app.services.registry import service_registry
from app.storage.database import Database


def rss_mb() -> float:
    return round(psutil.Process().memory_info().rss / (1024 * 1024), 2)


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round((pct / 100.0) * (len(ordered) - 1))))
    return round(ordered[idx], 3)


def main() -> None:
    vm = psutil.virtual_memory()
    print("=== AI-OS V2 Local Performance Benchmark ===")
    print(f"System RAM Total: {vm.total / (1024**3):.2f} GB | Available: {vm.available / (1024**3):.2f} GB")
    ram_start = rss_mb()
    print(f"Gateway Process RSS (baseline): {ram_start} MB")

    # 1. Routing benchmark across 51 EN+AR+adversarial prompts (x10 rounds = 510 classifications)
    dataset_path = ROOT / "gateway" / "tests" / "data" / "routing_eval_dataset.json"
    cases = json.loads(dataset_path.read_text(encoding="utf-8"))
    engine = IntentEngine()
    routing_latencies_ms: list[float] = []
    for _ in range(10):
        for c in cases:
            t0 = time.perf_counter()
            engine.classify(c["prompt"])
            routing_latencies_ms.append((time.perf_counter() - t0) * 1000.0)

    print(
        f"Intent Classification ({len(routing_latencies_ms)} runs): "
        f"p50={percentile(routing_latencies_ms, 50)} ms | "
        f"p95={percentile(routing_latencies_ms, 95)} ms | "
        f"mean={statistics.mean(routing_latencies_ms):.3f} ms"
    )

    # 2. SQLite WAL + Orchestrator end-to-end benchmark (temp DB)
    with tempfile.TemporaryDirectory(prefix="ai_os_bench_") as tmp:
        tmp_path = Path(tmp)
        db = Database(tmp_path / "bench.db")
        mem = MemoryManager(database=db)
        pol = PolicyEngine(database=db, workspace_root=tmp_path)
        for name in service_registry.services:
            service_registry.services[name].workspace = str(tmp_path / name)
        orch = Orchestrator(
            database=db,
            memory=mem,
            artifact_mgr=ArtifactManager(database=db),
            engine=engine,
            policy=pol,
            disp=Dispatcher(max_per_service=2),
        )
        alice = Principal("bench_user", DEFAULT_SCOPES, "fp_bench")

        conv_ms: list[float] = []
        for i in range(25):
            t0 = time.perf_counter()
            res = orch.execute_sync(
                principal=alice,
                prompt=f"What is HTTP status {200 + i}?",
                session_id="bench_conv",
                direct_responder=lambda p, h: "OK",
            )
            assert res["state"] == "COMPLETED"
            conv_ms.append((time.perf_counter() - t0) * 1000.0)

        dag_ms: list[float] = []
        for i in range(15):
            t0 = time.perf_counter()
            res = orch.execute_sync(
                principal=alice,
                prompt="Research SQLite concurrency and then write a Python parser code module",
                session_id=f"bench_dag_{i}",
                step_runner=lambda s, p: {"success": True, "data": {"status": "completed", "result": {"summary": "done"}}},
            )
            assert res["state"] == "COMPLETED"
            dag_ms.append((time.perf_counter() - t0) * 1000.0)

        ram_peak = rss_mb()
        db.close_connections()

    print(
        f"Orchestrator Direct-Chat Fast Path (25 runs, SQLite WAL): "
        f"p50={percentile(conv_ms, 50)} ms | p95={percentile(conv_ms, 95)} ms | success_rate=100.0%"
    )
    print(
        f"Orchestrator Multi-Step DAG (15 runs, 2 steps + verification, SQLite WAL): "
        f"p50={percentile(dag_ms, 50)} ms | p95={percentile(dag_ms, 95)} ms | success_rate=100.0%"
    )
    print(f"Gateway Process RSS (post-workload): {ram_peak} MB (delta={round(ram_peak - ram_start, 2)} MB)")
    print("Ollama Live Inference: SKIPPED (run on host with `ollama serve` active to measure live Qwen3 8B token/s)")


if __name__ == "__main__":
    main()
