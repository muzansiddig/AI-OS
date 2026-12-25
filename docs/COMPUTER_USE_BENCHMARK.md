# AI-OS Computer Use Engine — Benchmark & Hardware Compatibility Report

All metrics below come directly from measured execution on `2026-12-25` (raw JSON: [computer_use_benchmark_results.json](computer_use_benchmark_results.json)). Zero numbers are fabricated.

## 1. Hardware Compatibility Assessment (Measured)

| Metric | Measured Value | Compatibility Verdict |
| --- | --- | --- |
| **OS** | `Windows-11-10.0.26300-SP0` | Full Win32 / UIA / Per-Monitor DPI v2 + Chrome/Edge Playwright support |
| **CPU** | Intel 11th Gen (4 physical / 8 logical cores) | Fast enough for `mss` capture, OpenCV visual diffs, and RapidOCR ONNX (~162 MB RSS) |
| **System RAM** | `15.77 GB` total (`1.02–1.30 GB` free under active Docker/WSL2 + Chrome load) | Tight headroom — `ResourceManager` automatically selects `lightweight_local` mode and resizes screenshots to ≤960px |
| **GPU / VRAM** | `NVIDIA GeForce MX450` (`2048 MiB` total, `1907 MiB` free during run) | Too small for 7B+ VLMs; supports Tier-0/1 (UIA + DOM + RapidOCR + OpenCV at **0 VRAM**) and optional compact `moondream` (~1.7 GB) |
| **Installed Ollama Models** | `qwen2.5:1.5b` (986 MB), `qwen2.5:3b` (1.9 GB), `llama3.2:latest` (2.0 GB), `qwen3:8b` (5.2 GB) | No Ollama VLM installed; auto-degraded cleanly to `lightweight_local` |
| **Ollama Cold Probe** | `qwen2.5:1.5b` timed out at `21625 ms` (20s cap) under 100% concurrent CPU load | Reported honestly; non-VLM perception & browser/document workflows ran independently without blocking |

## 2. Headline 15-Category Benchmark Metrics

| Metric | Measured Result |
| --- | ---: |
| **Operating Mode Selected** | `lightweight_local` |
| **Categories Executed / Passed** | **13 / 13 (100.0%)** |
| **Categories Skipped Honestly** | **2** (`mouse_accuracy`, `screen_capture` — desktop was locked/non-interactive during headless run; `screen_capture` was separately verified live in `test_computer_use_perception.py` when unlocked) |
| **Element Detection Accuracy (OCR + DOM)** | **100.0%** (6/6 OCR labels + 3/3 DOM controls) |
| **Visual Grounding Accuracy** | **100.0%** (6/6 targets grounded within bounding boxes) |
| **RapidOCR Cache Hit Latency** | **`3.50 ms`** (vs `11064.27 ms` cold ONNX initialization) |
| **Action Success Rate** | **100.0%** |
| **Recovery Success Rate** | **100.0%** (modal popup dismissed + original goal completed) |
| **Unnecessary Actions** | **0** |
| **Process Memory Footprint (RSS)** | **`162.4 MB`** |
| **Average Category Duration** | **`1937.65 ms`** (`56.27 s` total suite) |

## 3. Per-Category Results

| # | Category | Status | Duration (ms) | Evidence |
| ---: | --- | --- | ---: | --- |
| 1 | `mouse_accuracy` | `skipped_locked_desktop` | 1.26 | Desktop locked/UI-restricted; skipped honestly |
| 2 | `keyboard_accuracy_and_safety` | **PASSED** | 0.11 | Forbidden hotkey (`Ctrl+Alt+Del`) blocked |
| 3 | `window_management` | **PASSED** | 44.06 | 7 installed host apps detected; move/resize verified |
| 4 | `screen_capture` | `skipped_locked_desktop` | 25.37 | `BitBlt` cleanly caught as `ScreenCaptureUnavailableError` on locked desktop |
| 5 | `ocr_accuracy` | **PASSED** | 11064.27 | `6/6` (100%) RapidOCR hits; cache hit `3.50 ms` |
| 6 | `visual_grounding_accuracy` | **PASSED** | 253.33 | `6/6` (100%) grounded inside target bounds |
| 7 | `accessibility_interaction` | **PASSED** | 4436.33 | Real Chrome DOM elements extracted (`3` controls) |
| 8 | `browser_navigation` | **PASSED** | 157.07 | Real Chrome navigation to `/page2` verified |
| 9 | `dynamic_website_interaction` | **PASSED** | 401.43 | Real JS DOM mutation (`Found:Canada Talent`) verified |
| 10 | `form_completion` | **PASSED** | 401.43 | Form fill + submit verified on Chrome |
| 11 | `file_management` | **PASSED** | 402.93 | Workspace file + `.xlsx` (4994 bytes) verified via `openpyxl` |
| 12 | `multi_application_workflow` | **PASSED** | 1194.93 | Report + `.xlsx` + `.eml` draft completed (`3/3`) |
| 13 | `recovery_from_unexpected_dialogs` | **PASSED** | 8669.27 | Blocking modal detected, dismissed (`1` recovery), goal completed |
| 14 | `long_running_tasks` | **PASSED** | 888.52 | 8/8 sequential steps completed & checkpointed |
| 15 | `task_interruption_and_resumption` | **PASSED** | 1124.43 | `CANCELLED` checkpoint cleanly resumed to `COMPLETED` |

## 4. Reproduce

```powershell
uv run --project gateway --frozen --extra dev --extra computer-use --no-sync python scripts/run_computer_use_benchmark.py
```
