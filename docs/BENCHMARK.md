# Live Ollama Benchmark (`docs/BENCHMARK.md`)

- **Model:** `qwen2.5:1.5b` (selected for ~1.34 GB free RAM / 16 GB total RAM)
- **Sandbox:** `DockerSandboxRunner` (no network, non-root, read-only rootfs)
- **Runs:** 0 / 30 passed (**0.0%**)
- **Reproduce:** `gateway\.venv\Scripts\python.exe scripts/run_ollama_benchmark.py`

## Top Failure Causes
- `Ollama preflight failed (ConnectTimeout`: 22 run(s)
- `t_prd`: 5 run(s)
- `t_req`: 2 run(s)

## Per-Run Summary
| Case | Run | State | Plan Source | Fallback | Tests Passed | Duration (s) | Failure Reason |
|---|---:|---|---|---:|---:|---:|---|
| unit_converter | 1 | FAILED | deterministic_fallback | True | False | 142.38 | t_prd: Unsupported objective without a working LLM: the built-in deterministic software_en |
| unit_converter | 2 | FAILED | deterministic_fallback | True | False | 142.16 | t_prd: Unsupported objective without a working LLM: the built-in deterministic software_en |
| unit_converter | 3 | PARTIAL_FAILURE | deterministic_fallback | True | False | 230.77 | t_req: Unsupported objective without a working LLM: the built-in deterministic software_en |
| library_loans | 1 | FAILED | deterministic_fallback | True | False | 140.3 | t_prd: Unsupported objective without a working LLM: the built-in deterministic software_en |
| library_loans | 2 | FAILED | deterministic_fallback | True | False | 146.42 | t_prd: Unsupported objective without a working LLM: the built-in deterministic software_en |
| library_loans | 3 | FAILED | deterministic_fallback | True | False | 135.72 | t_prd: Unsupported objective without a working LLM: the built-in deterministic software_en |
| clinic_appointments | 1 | PARTIAL_FAILURE | deterministic_fallback | True | False | 445.48 | t_arch: Unsupported objective without a working LLM: the built-in deterministic software_e |
| clinic_appointments | 2 | PARTIAL_FAILURE | deterministic_fallback | True | False | 162.16 | t_req: Unsupported objective without a working LLM: the built-in deterministic software_en |
| clinic_appointments | 3 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.58 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| url_shortener | 1 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.22 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| url_shortener | 2 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.2 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| url_shortener | 3 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.27 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| expense_tracker | 1 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.2 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| expense_tracker | 2 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.23 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| expense_tracker | 3 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.23 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| inventory_stock | 1 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.23 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| inventory_stock | 2 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.22 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| inventory_stock | 3 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.25 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| invoice_calculator | 1 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.22 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| invoice_calculator | 2 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.23 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| invoice_calculator | 3 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.3 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| event_rsvp | 1 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.25 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| event_rsvp | 2 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.22 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| event_rsvp | 3 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.36 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| note_vault | 1 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.23 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| note_vault | 2 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.22 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| note_vault | 3 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.25 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| coupon_validator | 1 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.22 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| coupon_validator | 2 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.27 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
| coupon_validator | 3 | NEEDS_FALLBACK_DECISION | unknown | True | False | 2.28 | Ollama preflight failed (ConnectTimeout: cannot reach Ollama at http://127.0.0.1:11434). E |
