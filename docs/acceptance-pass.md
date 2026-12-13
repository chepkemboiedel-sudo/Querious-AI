# MVP acceptance and accessibility pass (Issue #43, TMP-35)

Results of the MVP acceptance pass: every US-01 to US-13 check, the accessibility basics (RC-14), the browsers (RC-15), and a repository scan for secrets, write paths and raw-SQL paths. It adds no screen or feature.

- **Date:** 2026-12-13.
- **Commit:** `74fdec5` (branch `feature/43-acceptance-pass`, with `dev` at `6b99dd2` merged in).
- **Test data:** synthetic only (POLICY D-3).
- **Passing checks:** a passed check shows the steps worked, not that the meaning or the data is right (POLICY E-1). No accuracy figure is claimed here (POLICY E-4); measured results are in `eval/reports/` (#7).

## 1. Accessibility (RC-14, WCAG 2.1 AA basics)

| Check | How | Result |
|---|---|---|
| Automated scan of every screen | axe-core (dev dependency, owner-approved), WCAG 2.1 A and AA rules. `expectAccessible()` in `frontend/src/a11y.ts` is called in each screen's tests. Screens covered: 1 Start; 2 Data overview with sidebar; 3 Ask, with and without an error; 4 Clarify, before and after a choice; 5 Working at each stage and with the preview; 6 Answer with a bar chart, a line chart, a single value and an empty result, plus follow-ups and feedback; 7 the evidence cards at High, Medium and Low support, and the open replay; 8 No answer for every failure kind; 9 History, and a reopened answer | **Pass**: no violations |
| Colour contrast | jsdom computes no colours, so axe's contrast rule can't run in the component tests. `frontend/src/contrast.test.ts` checks every text colour currently used in `styles.css` (the list is in the test) against every surface it sits on: 4.5:1 for text, 3:1 for large text and focus rings (1.4.11) | **Pass**, after one fix (see Defects) |
| Keyboard | `keyboardProblems()` in `a11y.ts`, run on every scanned screen, checks three things: no positive `tabindex`, no element with a widget role that can't take focus, and no native control removed from the tab order. It can't see React click handlers on plain elements; the owner's Tab walk covers that. Existing tests already cover the native controls: Clarify radios, feedback buttons, follow-up chips, the table toggle and replay steps. A real-browser Tab walk is on the owner's checklist (section 3) | **Pass** (automated); browser walk in section 3 |
| Screen-reader labels | axe rules: names for buttons, inputs, landmarks, ARIA attributes and live regions. The owner's Narrator pass is in section 3 | **Pass** (automated); Narrator in section 3 |
| Status not shown by colour alone | Tests: Working stages are marked in words; support levels are written out ("High", "Medium", "Low", "Not available"); check outcomes are in words; History statuses are text; feedback is `aria-pressed` plus status text (`AskWorking`, `Evidence`, `History` and `Feedback` tests) | **Pass** |
| Every chart has its table | `AnswerScreen.test.tsx`: the bar and line charts each have a table, a result that can't be charted shows a table alone, and the table is shown by default | **Pass** |

## 2. User stories (SDD section 3 pass/fail checks)

| Story | Check (SDD) | Evidence | Result |
|---|---|---|---|
| US-01 | A valid CSV up to 50 MB loads within 10 s; a non-CSV or header-less file is rejected with a clear message | `test_datasets.py`, `test_load_timing.py` (`@slow`: run by hand on 2026-12-13 at `74fdec5`, 1 passed), `App.test.tsx` (Start) | Pass |
| US-02 | The overview lists every table, column, type and term | `test_schema_profile.py`, `App.test.tsx` (Data overview) | Pass |
| US-03 | A clear question returns a table and summary from an executed query; no number without a result | `test_question_api.py`, `test_explain.py`, `test_executor.py`, `AnswerScreen.test.tsx` | Pass |
| US-04 | Ambiguous questions show 2–3 meanings before anything runs; Continue is disabled until one is chosen; "None of these" runs nothing | `test_ambiguity.py`, `test_chosen_meaning.py`, `Clarify.test.tsx` | Pass |
| US-05 | Verification support from the fixed RC-17 policy with reasons; "Not available" instead of a score; full evidence shown | `test_trust.py`, `test_evidence.py`, `test_provenance.py`, `Evidence.test.tsx` | Pass |
| US-06 | An injected first-attempt failure is fixed within 3 attempts; failed attempts never show a result; the replay matches the audit | `test_self_correction.py`, `test_replay.py`, `Replay.test.tsx` | Pass |
| US-07 | Unsafe, forecast and missing-data requests stop before compilation (zero executions); after 3 failures, no answer or score | `test_rejection.py` (execution spy), `test_failure_details.py`, `Failure.test.tsx` | Pass |
| US-08 | History survives a restart; reopening shows the original answer and audit trail with no new execution | `test_history.py`, `History.test.tsx` | Pass |
| US-09 | Correct / Flag an issue is stored with the audit record and visible on reopen | `test_feedback.py`, `Feedback.test.tsx` | Pass |
| US-10 | Up to three validated follow-ups, each run as a new question | `test_followups.py`, `FollowUps.test.tsx` | Pass |
| US-11 | Risk class per RC-18; mandatory checks run before release; a failed join check blocks the answer | `test_risk.py`, `test_base_checks.py`, `test_medium_checks.py`, `test_high_checks.py` | Pass |
| US-12 | A term that refers to a missing column fails at load with a clear error | `test_semantic_layer.py` | Pass |
| US-13 | One command produces the evaluation report | `eval/run_eval.py`, `test_eval_harness.py`; first report `eval/reports/2026-12-13_gemini-3.5-flash-lite.md` (#7) | Pass: the command and report work. The measured results are below |

**Notes**

The Pass results in this table rest on the automated tests, which use the mock AI provider (AR-11). The real-model results are listed under "Open findings" below.

**Open findings from the first evaluation report (owner to classify)**
- **First evaluation report (2026-12-13, `gemini-3.5-flash-lite`):** execution accuracy 24.2% (8 of 33), so the 80% target is not met (E-4).
  - 62 of 112 runs (55%) ended in an AI service error and count as failures, so this run is not a fair measurement. A rerun with fewer service errors is needed before the accuracy figure means anything.
  - Clarification recall was 0 of 5.
  - G42 (unsupported) was answered with High support. It should be looked at.
  - Honest failure held: failed runs showing no number, 89 of 89; mandatory-check coverage, 23 of 23.
  - The owner decides whether these are non-blocking limitations, defects needing their own Issues, or reasons to record US-04 or US-07 as not passing until a fairer rerun.

**Other known limitations**
- `@slow` tests (`test_load_timing.py`) are not run in CI. They are run by hand before being cited.
- The production bundle is about 704 kB (Vite warns above 500 kB). This is acceptable for a local single-user app (H12).
- Mobile layouts are out of scope (non-goal).

## 3. Browsers and screen reader (RC-15): owner checklist

The owner runs this on the build from this pull request (`npm run dev` in `frontend/`, plus the backend), on current desktop versions. Mark each cell pass or fail, and add a note for any failure.

| Step | Chrome | Edge | Firefox |
|---|---|---|---|
| A. Start → Use the sample dataset → Data overview shows tables, columns and terms | | | |
| B. Ask "What was total revenue by segment in 2025?" → Working stages → Answer with chart **and** table, Verification support, Data used | | | |
| C. Ask an ambiguous question ("Revenue by region in 2025") → Clarify, pick a meaning → Answer shows "Meaning selected by you" | | | |
| D. On an answer: "How I got this" and "Replay correction" open, and step through with the keyboard | | | |
| E. Ask "What will sales be next quarter?" → No answer, with the reason and no number | | | |
| F. History → reopen an answer → it is unchanged; Correct / Flag an issue saves, and shows when reopened | | | |
| Keyboard only (no mouse) for A–F: Tab reaches every control in order, the focus ring is visible (including in the sidebar), Enter and Space work, and nothing traps focus | | | |
| Zoom to 200%: nothing is cut off or overlaps | | | |

**Narrator (Edge or Chrome):**
- [ ] Each screen's heading is read when it opens.
- [ ] Buttons and inputs are read with their names: Ask box, suggestions, Clarify radios, Continue, Correct, Flag an issue, follow-ups.
- [ ] The Working stages and the feedback result ("Marked correct · saved …") are announced.
- [ ] Verification support is read as a word (High, Medium, Low or Not available), not as a colour.
- [ ] The answer table is read with its column headers.

## 4. Repository scan (secrets, write paths, raw SQL)

Run on 2026-12-13 against the #43 branch (from `dev`).

| Scan | Result |
|---|---|
| Tracked `.env`, key, PEM or credential files (`git ls-files`) | None |
| Key-like strings (Google `AIza…`, `sk-…`, `ghp_…`, quoted `api_key = "…"`) | None |
| Where the API key is read | Only `backend/app/llm/gemini.py`, from the `GEMINI_API_KEY` environment variable. It is sent only in a request header, kept out of `repr`, and redacted from errors (POLICY D-2; `test_llm_provider.py`; #7's key test) |
| Write SQL in `backend/app` | Only in two places, neither reachable from a question: dataset loading (`loader.py`, `CREATE TABLE … read_csv`, the app's own load step) and the append-only audit log (`audit/events.py`, whose triggers abort `UPDATE` and `DELETE`, H10). Question queries pass the single-`SELECT` gate on a read-only connection (H3; `test_executor_read_only.py`, `test_executor.py`) |
| Routes that accept SQL text | None. Request bodies carry a file, a question, a chosen meaning's id, or a rating (`correct` or `incorrect`). The frontend has no SQL input and no `import.meta.env` secrets |
| Model SDK or baseline reachable from the app (H13, H14) | None (`backend/scripts/import_scan.py`, `test_import_scan.py`) |

## 5. Defects found

| Defect | Size | Action |
|---|---|---|
| The teal focus ring on the navy sidebar was 2.62:1, under WCAG 1.4.11's 3:1 | Small | Fixed in this PR: `.sidebar :focus-visible` uses `#8fdcd3` (9.99:1 on navy). `contrast.test.ts` guards it |

Defects from the owner's browser and Narrator pass will be added here. Small ones are fixed in this PR; larger ones get their own Issue.
