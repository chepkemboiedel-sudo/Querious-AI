# Querious-AI
A transparent self correcting natural language interface for data analysis 
Querious AI lets anyone ask questions about their data in plain English and shows how each answer was found. 

## Run it locally

Querious runs on one machine: a FastAPI backend and a React frontend, with local data files only (no hosted database, no accounts).

### Requirements

- Python 3.12 (on Windows use `py -3.12`; another default `python` version will not work)
- Node.js 22 LTS (22.12 or later) and npm

### Backend (`backend/`)

```powershell
cd backend
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1          # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
pytest                              # tests use the mock LLM provider only; no network
uvicorn app.main:app --reload       # http://127.0.0.1:8000/health -> {"status": "ok"}
```

The backend checks `backend/app/pipeline/checks/base_checks.yaml`, `medium_checks.yaml` and `high_checks.yaml` (the result checks and their thresholds) when it starts. If any of them is missing or malformed, it does not start, and the error names the file and the problem.

`pytest` skips the slow, local-only timing test (a generated 50 MB CSV must load within 10 seconds, US-01). Run it on request with `pytest -m slow`. CI does not run it.

### Your dataset

One dataset is active at a time. It is stored in the local `data/` folder (not committed; set `QUERIOUS_DATA_DIR` to use another folder) and is still there after a restart. Loading another dataset replaces it.

- `POST /datasets/upload` (form field `file`): one `.csv` file, UTF-8, with a header row and at least one data row, up to 50 MB. Other files are rejected with a message that says why.
- `POST /datasets/sample`: the built-in fictional sample, `customers` and `orders` (`backend/app/pipeline/sample_data/`).
- `GET /datasets/active`: the active dataset's stored profile, or `null`: its name, `fingerprint` (SHA-256 of the loaded file bytes), each table's `row_count` and `columns` (name and inferred DuckDB type), and `examples` (up to five values per text column, for local display on the Data overview only; never sent to the LLM). The upload and sample endpoints return the same shape.

Column names are assumed to be in English (ASSUMPTION-01). This is not enforced.

### Business terms (`semantic_layer.yaml`)

A data steward defines business terms, metrics and allowed joins offline in `semantic_layer.yaml` at the repository root, one section per dataset: `sample` for the built-in sample, or an upload's file name (case is ignored). The format is documented in `backend/app/semantic/schema.py`. Set `QUERIOUS_SEMANTIC_LAYER` to read another file.

- The active dataset's section is checked against its schema every time it becomes active. A definition that refers to a missing table or column, or that the format cannot express, is rejected with a message that names it, and the load fails (the previous dataset stays active).
- A dataset with no section has no terms, metrics or joins. That is not an error.
- `GET /semantic/terms`: every term of the active dataset with its description, plus the semantic-layer `version` recorded for audit, or `null` with no active dataset. No endpoint can edit terms.

### Questions

The planner uses Google Gemini when `GEMINI_API_KEY` and `QUERIOUS_LLM_MODEL` are set in the backend's environment. Without them a question fails at the planning stage with a clear message, and nothing runs on your data. Tests always use the mock provider.

- `POST /questions` with `{"question": "..."}`: starts one run (ambiguity check, plan, check, compile, run, summary) and returns `{"question_id": ...}` at once.
- `GET /questions/{question_id}`: the current `stage` (`understanding`, `planning`, `checking`, `running`) while `state` is `working`, and from planning on the current `attempt` with `max_attempts` (3), for "Attempt n of 3". The browser polls it about every 500 ms. Once the plan is checked and before the read-only query runs, it also returns a `preview`: the plan's operations, its risk class (Low, Medium or High) with a short reason, and the extra checks that class adds. The Working screen and its "Ask your data" card show it. Nothing waits for the user, and a corrected plan replaces the preview. It has no SQL and promises neither accuracy nor timing. A plan that fails validation, a database error or a failed result check sends that error back to the planner for another attempt, at most three in all; an empty result does not. Medium and High plans also get the Medium-risk checks (aggregate type, blank values, grouping grain, date boundaries), and High plans the High-risk checks (declared join keys, an independent recount of totals and terms, and, after a choice on the Clarify screen, that the plan uses the chosen meaning); a required check that cannot run ends the run with `checks_unavailable` and no retry. Every released answer's provenance (sources, dataset fingerprint, columns, joins, filters, date boundaries, rows considered, each source's contributing rows for a join, returned rows and truncation) is recorded in the audit log as a `provenance` event; if it cannot be recorded, the run ends with `provenance_incomplete` and no number. Each answer also gets verification support (High, Medium or Low) from the fixed trust policy (`trust-policy-v1`), with templated reasons, recorded as a `trust_assessment` event: High when nothing was corrected and no warning remains, Medium after a corrected attempt, Low when any check left a warning or the result was truncated. Not available blocks the answer. It is never a percentage, and it is not a probability that the answer is correct. Database errors go to the model with their literal values removed, and the full error stays in the local audit log. When the run finishes, `state` is `done` with the `answer` (headline, summary, "How I read your question", plan steps, table and, after a choice on the Clarify screen, the `chosen_meaning`, plus up to three `follow_ups`: questions built by fixed templates from the checked plan and the dataset's columns, each validated before it is shown, with no model call; picking one asks it as a new question), or `failed` with the reason, the stages tried, the attempts made and, for a failure about the question, a `rephrasing` built from the dataset's columns, and no number. Beside the failure it lists `attempts` (each attempt's stage, reason and whether it ran a query) and `queries_run`; once a query has run, the message never says that nothing was run. The browser shows this on the "No answer" screen (screen 8), with Rephrase and, when the AI service failed, Try again. Data changes, forecasts, "why" questions and other unsupported requests are refused by fixed rules before the AI is called or anything runs; a question about data the dataset does not have is refused as `missing_data` before anything is compiled. If the AI service is unavailable, timed out, rate-limited or not set up, the run fails at once with that service error. It never contains SQL. If the question has more than one meaning, `state` is `clarify` with two or three `alternatives` (each an `id` and its `measure`, `grouping` and `time_period` text), and nothing has run yet.
- `POST /questions/{question_id}/selection` with `{"alternative_id": <id>}`, or `{"alternative_id": null}` for "None of these, rephrase" (runs nothing): accepted once, only while `state` is `clarify` (409 otherwise, 422 for an id that was not offered). The choice is revalidated and recorded, then the run goes on and is polled as before.
- `GET /questions/{question_id}/events`: the run's audit events from `data/audit.sqlite`: the question with the dataset fingerprint, the ambiguity check and the user's choice, the plan with the model, the plan's risk class with its rules, its registry checks and the risk-policy and check-registry versions, the compiled SQL, the execution metadata, each result check's outcome (`passed`, `failed`, `warning` or `unavailable`, with the check configuration's version), any errors, the capability result and how each attempt ended (`not_executed`, `executed_failed_checks` or `answer_released`), the released `answer` as shown (its text, follow-up questions and result rows: the only event with result values, kept in the local file and never sent to the model), the question's `outcome`, and any `feedback`. The question event also records the semantic-layer and plan-schema versions. It is read-only and answers only after the run has finished (409 before that).
- `GET /history`: History (screen 9 in the sidebar), read only from the local audit log: one row per question asked on this computer, newest first, with its status, verification support, the meaning chosen on the Clarify screen and the rating (Not rated until rated). It survives a restart. There is no route that clears it (POLICY D-4).
- `GET /history/{question_id}`: reopens one question exactly as recorded, in the same shape as `GET /questions/{question_id}`, so it shows on the Answer or No answer screen with its evidence and replay. Nothing is rerun and no AI is called (POLICY P-7). Each answer keeps the fingerprint of the dataset it used, even after Change dataset (POLICY D-6). Evidence and replay also read from the audit log after a restart.
- `POST /questions/{question_id}/feedback` with `{"rating": "correct" | "incorrect"}`: the "Correct" and "Flag an issue" buttons on the answer (POLICY P-7). Each rating is a new event in the append-only audit log, linked to the released answer; the latest one counts and shows in History. It changes nothing else, runs nothing and calls no AI. 409 when the question has no released answer, 404 for an unknown question.
- `GET /questions/{question_id}/replay`: the correction replay ("Replay correction" in the Verification support card), read only from the audit log: each attempt's number, stage, outcome (Not executed, Executed but failed checks, Answer released), reason, error, plan change and, only when its query reached the database, its SQL. It calls no AI and runs no query, so it is the same after a restart. 409 while the run is working, 404 for an unknown question.
- `GET /questions/{question_id}/evidence`: what the Verification support and Data used cards (screen 7) show, read from the audit log by fixed templates: the recorded verification support with its reasons and the not-a-probability note, the Data used provenance (sources, columns, rows considered, filters, rows per source, returned rows, fingerprint), and for "How I got this" the risk class, the checks grouped by risk and the executed SQL exactly as recorded. `evidence` is `null` when no verification support was recorded; 409 before the run has finished. The browser shows SQL only inside "How I got this" and "Replay correction" (POLICY P-3). Open `http://127.0.0.1:8000/docs` to try them all.

### Frontend (`frontend/`)

```powershell
cd frontend
npm ci
npm run dev                         # http://localhost:5173 (start the backend first; /datasets, /semantic, /questions
                                    # and /health are proxied to http://127.0.0.1:8000)
npm test
npm run build                       # output in frontend/dist/
```

### Import and dependency scan

From the repository root. It fails on a hosted-database driver or account library (H12), a model SDK imported outside `backend/app/llm/` (H13), or an import of `eval/` from `backend/app` (H14). It uses the standard library only.

```powershell
py -3.12 backend/scripts/import_scan.py
```

CI (`.github/workflows/ci.yml`) runs the scan, the backend tests and the frontend tests and build on every pull request into `dev`. It uses no secrets and a read-only token.

## Gold set (evaluation)

`eval/gold/gold_set.json` holds the 46 owner-labelled gold questions (Issue #42): the frozen two-table sample, the fixed evaluation date 2026-06-01, and for each answerable question a gold plan, gold result and risk class. Two small synthetic fixtures cover blank values and truncation. To check every gold result independently of Querious (standard library only, from the repository root):

```powershell
py -3.12 eval/gold/recompute.py
```

How the set was made and checked is in `eval/gold/METHOD.md`. `backend/tests/test_gold_set.py` runs in `pytest`.

### Evaluation run (developer only, real model)

One command runs every gold question through the real pipeline and writes a report with its denominators to `eval/reports/` (Issue #7). Each answerable question runs three times. It calls the real model, so it never runs in CI or `pytest` (those use the mock provider). It uses its own throwaway data folder, so the app's dataset and History are untouched. From the repository root:

```powershell
$env:GEMINI_API_KEY = "<your key>"   # environment only, never a file in the repo
backend\.venv\Scripts\python.exe eval\run_eval.py --model gemini-3.5-flash-lite --pause 4
```

- `--model` picks the model for this run (otherwise `QUERIOUS_LLM_MODEL`), so candidates can be compared (OD-1).
- `--pause` waits that many seconds before each real model run, to stay under a rate limit.
- Runs the AI service refused stay in the denominators as failures, and the report counts them.
- The 80% execution-accuracy figure is a target the report compares against, not an assumption (POLICY E-4).

## Supported browsers

Current desktop versions of Chrome, Firefox and Edge. Mobile layouts are not supported in the MVP.
