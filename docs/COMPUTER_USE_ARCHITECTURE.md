# AI-OS Computer Use Engine — Architecture, Audit & File Manifest

## 1. Repository Audit Summary

Before adding code, AI-OS (`main` @ `985a6c8`) was audited end-to-end:
- **Reused as-is:** `DesktopAutomationController` (14 `/desktop/*` routes, 18 DB-persisted permissions, SHA-256 plan/sensitive-action digests, lock-free CAS E-Stop), `PolicyEngine`, `DecisionEngine` (`decision_records`), `VerificationEngine`, `WorkspaceJail`, `URLSecurityValidator`, `DockerSandboxRunner`, and SQLite persistence (`runtime_data/ai_os.db`).
- **Extended cleanly:** `DesktopBackend` (additive mouse/window primitives preserving `MockDesktopBackend` & `UnconfiguredDesktopBackend`), `ModelScheduler` (fixed 10s semaphore queue starvation, added multimodal `images` + `vision` tier + explicit `unload_model` via `keep_alive=0`), `VerificationEngine` (added independent `.xlsx` workbook verification), and `gateway/app/main.py` (4 `/computer-use/*` endpoints).
- **Consolidated (no duplicate engines):** Interactive browser control converged onto one `PlaywrightBrowserAdapter` (Chrome, Edge, Firefox, Chromium CDP), while `services/browser-use/app/web_research.py` remains the lightweight read-only HTTP fast path.

## 2. Target Architecture

```mermaid
flowchart TB
    subgraph Control["Existing AI-OS Control & Governance Plane"]
        API["FastAPI Gateway (/desktop/*, /computer-use/*)"]
        Ctrl["DesktopAutomationController + PolicyEngine + ActionSafetyClassifier (4 Tiers)"]
        DB["SQLite (decision_records, desktop_*, computer_use_checkpoints)"]
    end

    subgraph Engine["Modular Computer Use Engine (gateway/app/computer_use/)"]
        Loop["ClosedLoopComputerUseRunner + RecoveryAgent + CheckpointStore"]
        Strat["InteractionStrategyEngine (UIA -> DOM/CDP -> App/OS API -> OCR -> VLM -> Coords)"]
        subgraph Perception["Computer Perception Engine"]
            Cap["ScreenCaptureEngine (mss + DPI v2 + Adaptive Resize)"]
            OCR["OCREngine (RapidOCR ONNX + LRU Frame Cache)"]
            Vis["VisionAnalyzer (OpenCV Diff, Loading, Modal, Contours, Challenges)"]
            Gnd["VisualGrounder (Tiered Semantic -> OCR+CV -> Optional Local VLM)"]
        end
        subgraph Adapters["Unified Interaction Abstraction Layer"]
            WinIn["WindowsInputAdapter (Win32 SendInput + Clipboard + E-Stop)"]
            WinWin["WindowsWindowAdapter (Win32 Enum/Focus/Move/Resize/Launch)"]
            WinUIA["WindowsUIAAdapter (Dedicated COM MTA Worker Thread)"]
            WinOS["WindowsOSAdapter (Least-Privilege Files/Processes/PowerShell)"]
            Br["PlaywrightBrowserAdapter (Chrome/Edge/Firefox + CDP + Profiles)"]
            Docs["SpreadsheetBuilder (openpyxl) + LocalEmailDraftBuilder (.eml)"]
            ResExt["InternetIntelligenceExtractor (found / inferred / not_verified)"]
        end
        subgraph LocalAI["Local AI Infrastructure"]
            Reg["ModelCapabilityRegistry"]
            ResMgr["ResourceManager (psutil + nvidia-smi + Degraded Modes)"]
            Sched["Enhanced ModelScheduler (Ollama Multimodal + Unload)"]
        end
    end

    API --> Ctrl --> Loop
    Loop --> Perception
    Loop --> Strat --> Adapters
    Loop --> DB
    Strat --> DB
    Gnd --> Sched
    Sched --> Reg
    Sched --> ResMgr
```

## 3. Technology Selection & Dependency Compatibility Report

All Computer Use dependencies are isolated inside `[project.optional-dependencies] computer-use` in `gateway/pyproject.toml` and locked in `gateway/uv.lock` so core gateway, `Dockerfile`, and Vercel serverless deployments remain unaffected unless `--extra computer-use` is explicitly installed.

| Area | Selected Library (Locked Version) | Alternatives Rejected & Why |
| --- | --- | --- |
| Screen Capture | `mss==10.2.0` + `pillow==13.0.0` | `DXcam` avoided (DirectX/COM fragility on Python 3.12); `PIL.ImageGrab` lacks full multi-monitor DPI control. |
| OCR | `rapidocr-onnxruntime==1.4.4` (`onnxruntime==1.32.0`) | `PaddleOCR` rejected (>1.2 GB install, `numpy<2`/protobuf conflicts, >1.5 GB RAM); `Tesseract` not installed on host and weaker on styled UIs. |
| Image Diff & CV | `opencv-python==5.1.0.95` + `numpy==2.5.5` | Pulled once by `rapidocr-onnxruntime`; avoided adding `opencv-python-headless` alongside it to prevent duplicate `cv2` wheels. |
| Windows UIA & Input | `pywinauto==0.6.9`, `pywin32==312`, `comtypes==1.5.1`, `pyperclip==1.11.0`, Win32 `ctypes` `SendInput` | `pyautogui` rejected (redundant deps, poor Per-Monitor DPI scaling). COM calls isolated on a single `COINIT_MULTITHREADED` thread. |
| Browser Automation | `playwright==1.66.1` (Async API + CDP) | Drives host Chrome & Edge immediately + optional Firefox; exposes native CDP sessions; async loop thread avoids FastAPI event-loop conflicts. |
| Spreadsheets | `openpyxl==3.1.5` | Pure Python, read/write/verify `.xlsx`, ~2 MB vs heavy `pandas`. |

### Security Audit Disclosure (`pip-audit`)
- Core `gateway` dependencies: **0 known vulnerabilities**.
- Optional `computer-use` extra (`pip-audit` run on `2026-12-25`): reported **1 advisory** — `pillow 13.0.0` (`CVE-2026-137940`, no fixed release version listed yet). No other vulnerabilities across all 78 locked packages.

## 4. File-by-File Manifest

### Modified Files
- `gateway/pyproject.toml`, `gateway/uv.lock` — Added optional `computer-use` extra and locked exact resolved versions (78 packages total).
- `gateway/app/config.py` — Added `vision_model` and `computer_use_*` adaptive resource settings.
- `gateway/app/orchestration/model_scheduler.py` — Fixed 10s queue timeout starvation via cooperative cancel polling, added multimodal `images` support, `vision` tier, and explicit `unload_model()` (`keep_alive=0`).
- `gateway/app/desktop/backend.py` — Added backward-compatible mouse/window methods (`move_mouse`, `double_click`, `right_click`, `drag_drop`, `move_window`, `resize_window`, `minimize_window`, `maximize_window`) on `DesktopBackend` & `MockDesktopBackend`.
- `gateway/app/intelligence/verifier.py` — Added `VerificationEngine.verify_spreadsheet_artifact()` for independent `.xlsx` verification.
- `gateway/app/main.py` — Added `/computer-use/status`, `/computer-use/models`, `/computer-use/checkpoints`, and `/computer-use/checkpoints/{task_id}`.

### Created Files
- `gateway/app/computer_use/schemas.py` — Core typed dataclasses & enums (`OperatingMode`, `InteractionMethod`, `ActionCategory`, `CaptureFrame`, `OCRBox`, `DetectedElement`, `GroundingCandidate`, `UIStateSnapshot`, `InteractionDecision`, `VerificationDiff`, `ActionOutcome`, `LoopCheckpoint`, `ModelCapabilityEntry`, `HardwareSnapshot`).
- `gateway/app/computer_use/models/registry.py` — `ModelCapabilityRegistry` separating OCR, fast, reasoning, and vision models with measured telemetry.
- `gateway/app/computer_use/models/resource_manager.py` — `ResourceManager` probing real CPU/RAM (`psutil`) and GPU VRAM (`nvidia-smi`), selecting degraded modes, and coordinating unload-before-switch.
- `gateway/app/computer_use/perception/{capture,ocr,vision,grounding,engine}.py` — Multi-monitor DPI capture, RapidOCR + frame-hash LRU cache, OpenCV diff/modal/contour/challenge detector, tiered semantic->OCR->VLM grounder, and `ComputerPerceptionEngine`.
- `gateway/app/computer_use/adapters/{windows_input,windows_windows,windows_uia,os_windows,browser_playwright,composite_backend}.py` — Interchangeable Win32, UIA, least-privilege OS, Playwright+CDP browser, and composite `DesktopBackend` adapters.
- `gateway/app/computer_use/safety/classifier.py` — 4-tier `ActionSafetyClassifier` (`READ_ONLY`, `REVERSIBLE`, `SENSITIVE`, `IRREVERSIBLE`) + untrusted webpage prompt-injection isolation.
- `gateway/app/computer_use/strategy/engine.py` — `InteractionStrategyEngine` with dynamic priority selection, mid-task method switching, stale-reference invalidation, and `decision_records` audit logging.
- `gateway/app/computer_use/loop/{checkpoints,recovery,runner}.py` — SQLite `CheckpointStore`, deterministic `RecoveryAgent`, and 10-step `ClosedLoopComputerUseRunner`.
- `gateway/app/computer_use/documents/{spreadsheet,email_draft}.py` — Jailed `.xlsx` builder/verifier and `.eml` draft creator (never sends mail).
- `gateway/app/computer_use/research/extractor.py` — `InternetIntelligenceExtractor` separating `found`, `inferred`, and `not_verified` fields without fabricating missing data.
- `gateway/tests/test_computer_use_{models,perception,adapters,strategy,loop}.py` — Automated unit & live integration suites.
- `scripts/run_computer_use_benchmark.py`, `scripts/computer_use_acceptance_tests.py` — Repeatable 15-category benchmark and Phase 10 Real-World Acceptance Tests A–E.
