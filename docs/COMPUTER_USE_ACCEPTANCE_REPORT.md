# AI-OS Computer Use Engine — Final Real-World Acceptance Report (Phase 10)

Executed live on `2026-12-25T12:32:56Z` using real Google Chrome (`Playwright` + `CDP`), real `RapidOCR` ONNX + `OpenCV` perception, real `openpyxl` Excel verification, and real `.eml` draft generation. Raw JSON: [computer_use_acceptance_results.json](computer_use_acceptance_results.json).

## Overall Result: **5 / 5 PASSED**

| Test | Workflow | Result | Duration | Key Verified Evidence |
| --- | --- | --- | ---: | --- |
| **TEST A** | Browser Research: 20 Canadian recruitment companies -> official sites -> verified Excel | **PASSED** | `113.08 s` | 20/20 companies visited in live Chrome; **17/20** official sites verified (`7` with verified public emails, `11` with verified Canadian phone numbers, `0` fabricated values); `canadian_recruitment_companies.xlsx` independently verified + 3 live screenshots |
| **TEST B** | Desktop Workflow: Document -> structured extraction -> verified Excel in target directory | **PASSED** | `1.24 s` | Read `inbox/q4_operations_brief.txt` (382 chars), extracted 4 regional rows, created & verified `exports/q4_operations_summary.xlsx` (sheet `Q4 Operations`, all 4 columns & 4 rows verified via `VerificationEngine`) |
| **TEST C** | Multi-Application Workflow: Live browser research -> Markdown report -> email draft | **PASSED** | `9.95 s` | Visited live `playwright.dev` & `fastapi.tiangolo.com` (HTTP 200), generated `reports/tech_brief.md`, prepared reviewable `reports/tech_brief_draft.eml` with attachment (`email_sent: false`) + screenshot |
| **TEST D** | Visual Recovery: Unexpected blocking modal popup -> recovery -> task completion | **PASSED** | `13.81 s` | Visual perception detected blocking `Warning` modal popup; `RecoveryAgent` selected `dismiss_modal` (`OK`), cleared overlay, clicked `Export Ledger`, verified `EXPORT COMPLETED: 42 RECORDS` + before/after screenshots |
| **TEST E** | Unknown Interface: Randomized IDs & randomized layout (zero hardcoded coords/selectors) | **PASSED** | `11.18 s` | Randomized DOM IDs (`fld_39874`, `act_25314`) at random offset `(198, 58)`; grounded dynamically by natural-language labels alone (`"Client Reference Code"`, `"Generate Summary"`), verified `ALLOCATED:CA-2026-991` + before/after screenshots |

## TEST A Highlights (Honest Provenance Verification)

- **Zero Fabrication Guarantee:** Every field is tagged `found` or `not_verified`. Companies that only publish web contact forms without plain-text emails (e.g., Robert Half Canada, Hays Canada, Adecco Canada, Manpower Canada, TEKsystems Canada) have `Public Email(s)` left blank and `Email Provenance = not_verified` with their verified Contact Page URL recorded.
- **Sample Live Extracted Records:**
  - **Michael Page Canada** (`https://www.michaelpage.ca/contact-us`): `montreal@michaelpage.ca`, `toronto@michaelpage.ca`, `+1-514-228-1440`, `+1-416-306-3900`
  - **Swim Recruiting** (`https://swimrecruiting.com/contact/`): `info@swimrecruiting.com`, `+1-604-689-7946`, `Vancouver, Canada`
  - **Altis Recruitment** (`https://www.altis.com/contact-us`): `accessibility@altisrecruitment.com`, `media@altisrecruitment.com`, `+1-877-579-5808`, `+1-416-214-9280`, `+1-613-230-5393`
  - **LRO Staffing** (`https://www.lrostaffing.com/contact/`): `info@lrostaffing.com`, `+1-613-566-7048`
  - **Bilingual Source** (`https://bilingualsource.com/contact-us/`): `resumes@bilingualsource.com`, `sales@bilingualsource.com`, `+1-416-515-8880`
  - **S.i. Systems** (`https://www.sisystems.com/contact/`): `+1-403-263-1200`, `+1-604-648-6217`, `Calgary, Vancouver, Edmonton, Mississauga`
  - **Three sites** (`Robert Walters Canada`, `Procom`, `Angus One`) returned minimal/JS-gated landing text on the initial navigation and were honestly marked `not_verified` rather than guessed.

## Honest Scope & Remaining Limitations
- **Live unlocked Windows GUI tests (`SetCursorPos` / `Notepad` UIA):** Code and tests are implemented and pass all security/hotkey/E-Stop/COM guards; when Windows is locked or commands run inside a UI-restricted job sandbox, `is_interactive_desktop_unlocked()` detects the restriction and skips live Win32 cursor/window tests rather than fabricating results. Run `pytest gateway/tests/test_computer_use_adapters.py` from an unlocked local Windows terminal to exercise live Notepad UIA + Win32 cursor movement directly.
- **Local VLM Grounding:** Implemented end-to-end (`VisualGrounder` + multimodal `ModelScheduler` + `ResourceManager` unload-before-switch) and verified via `ModelScheduler` test doubles; no Ollama VLM is currently pulled on this host (`ollama pull moondream` enables `FULL` mode when ≥3.5 GB RAM is free).

## Reproduce

```powershell
uv run --project gateway --frozen --extra dev --extra computer-use --no-sync python scripts/computer_use_acceptance_tests.py
```
