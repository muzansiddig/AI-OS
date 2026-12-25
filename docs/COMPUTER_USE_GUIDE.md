# AI-OS Computer Use Engine — Installation, Configuration, Troubleshooting & Developer Guide

## 1. Installation (Windows 11)

The Computer Use Engine is packaged as an optional extra (`computer-use`) on `gateway/pyproject.toml` so core gateway, CI, Docker, and Vercel installs remain lightweight.

```powershell
# Install core + dev + computer-use locked dependencies
uv sync --project gateway --frozen --extra dev --extra computer-use
```

### Browser Prerequisites
- **Google Chrome** and **Microsoft Edge** are used directly via Playwright's native channels (`channel="chrome"` / `channel="msedge"`) — no extra browser download is required if Chrome or Edge is installed.
- **Mozilla Firefox (optional):** Run `uv run --project gateway playwright install firefox` to enable Firefox automation.

### Optional Local Vision Model (Ollama)
AI-OS operates fully in `lightweight_local` mode (UIA + Playwright DOM/CDP + RapidOCR + OpenCV = **0 VRAM**). To enable optional Tier-2 VLM visual grounding for unlabeled icons when ≥3.5 GB RAM is free:

```powershell
ollama pull moondream        # ~1.7 GB — fits in 2 GB VRAM GPUs (e.g. MX450)
# OR
ollama pull qwen2.5vl:3b     # ~3.2 GB — stronger grounding on 4+ GB VRAM / 16+ GB RAM
```

## 2. Environment Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `AI_OS_COMPUTER_USE_MODE` | `auto` | `auto`, `full`, `lightweight_local`, or `headless_safe` |
| `AI_OS_VISION_MODEL` | `moondream` | Local Ollama model used by `ModelScheduler(..., model_tier="vision")` |
| `AI_OS_CU_MAX_IMAGE_WIDTH` | `1280` | Max resized screenshot width (auto-reduced to `960` when free RAM < 1.5 GB) |
| `AI_OS_CU_OCR_CACHE_SIZE` | `64` | Bounded LRU frame-hash cache size for `OCREngine` |
| `AI_OS_CU_BROWSER_CHANNEL` | `chrome` | Default Playwright channel (`chrome`, `msedge`, `chromium`, `firefox`) |
| `AI_OS_CU_HEADLESS` | `false` | Run browser headless (`true` for background/CI runs) |

## 3. API Endpoints

- `GET /computer-use/status` — Live CPU/RAM/VRAM hardware snapshot, operating mode, installed local models, and desktop capabilities.
- `GET /computer-use/models` — Query `ModelCapabilityRegistry` (`?installed_only=true&vision_only=false&task=planning`).
- `GET /computer-use/checkpoints` — List owner-isolated closed-loop task checkpoints.
- `GET /computer-use/checkpoints/{task_id}` — Inspect a specific checkpoint's completed/pending steps and recovery history.
- Existing `/desktop/*` routes (`POST /desktop/sessions`, `approve`, `activate`, `actions`, `stop`) enforce owner-delegated approval and sub-millisecond E-Stop.

## 4. Troubleshooting

| Symptom | Cause | Resolution |
| --- | --- | --- |
| `ScreenCaptureUnavailableError: BitBlt failed` | Windows screen is locked, asleep, or running in a non-interactive service session. | Unlock the interactive Windows desktop session before live screen capture. |
| Live mouse/window tests skipped (`skipped_locked_desktop`) | Running inside a UI-restricted job sandbox or locked desktop where `SetCursorPos`/`OpenInputDesktop` is denied. | Run from an ordinary unlocked Windows terminal outside UI-restricted sandboxes. |
| `RPC_E_CHANGED_MODE` with UIA | COM apartment conflict on FastAPI worker threads. | Always invoke UIA through `WindowsUIAAdapter` (runs on dedicated MTA `_COMWorkerThread`). |
| Playwright event-loop error inside FastAPI | Sync Playwright invoked inside `uvicorn` asyncio loop. | Always use `PlaywrightBrowserAdapter` (isolates `async_playwright` on `_AsyncLoopThread`). |
| High RAM / slow Ollama responses | Running Docker WSL2 + Chrome + 8B model on 16 GB RAM / 2 GB VRAM. | Keep `AI_OS_COMPUTER_USE_MODE=auto` (`lightweight_local`); use `qwen2.5:3b` or `qwen2.5:1.5b` and let `ResourceManager.prepare_model_switch()` unload idle models. |

## 5. Developer Guide — Extending the Engine

- **Adding an Interaction Adapter:** Implement clean typed methods under `gateway/app/computer_use/adapters/` and register dispatch in `ClosedLoopComputerUseRunner._dispatch_action()` and `InteractionStrategyEngine.build_preference_chain()`.
- **Adding a Safety Rule:** Update `_ACTION_BASE_TIER` or escalation regexes in `gateway/app/computer_use/safety/classifier.py`; Tier-4 irreversible operations must always pause in `WAITING_CONFIRMATION` without explicit human confirmation.
- **Adding a Recovery Strategy:** Extend `RecoveryAgent.diagnose()` in `gateway/app/computer_use/loop/recovery.py` with bounded retries and loop-prevention checks.
- **Running Tests:**
  ```powershell
  uv run --project gateway --frozen --extra dev --extra computer-use --no-sync pytest gateway/tests/test_computer_use_*.py -v
  ```
