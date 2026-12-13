r"""The one-command evaluation harness (TMP-34, Issue #7; US-13, SDD §7.2).

Runs every gold question in ``eval/gold/gold_set.json`` through the real Querious pipeline (the same
``run_question`` the app uses, with all its checks) and writes an honest report with its
denominators to ``eval/reports/``.

    # from the repository root, with the backend's virtual environment; the key comes only from the
    # environment (POLICY D-2) and the model from --model or QUERIOUS_LLM_MODEL (OD-1)
    $env:GEMINI_API_KEY = "<your key>"
    backend\.venv\Scripts\python.exe eval\run_eval.py --model gemini-3.5-flash-lite --pause 4

- **Model from configuration (OD-1):** ``--model`` sets ``QUERIOUS_LLM_MODEL`` for this run only;
  without it the environment's ``QUERIOUS_LLM_MODEL`` is used. The key is read only from
  ``GEMINI_API_KEY``. All model calls go through the provider interface (H13).
- **Real calls only here (AR-11):** CI and ``pytest`` use the mock provider. Questions with
  ``scripted_responses`` (the correction-limit case) always use the scripted mock.
- **Isolated data:** every run uses its own throwaway data folder (``QUERIOUS_DATA_DIR``), so the
  app's active dataset and audit log are never touched. Only schema, terms and the question go to
  the model (H4); the pipeline enforces that, the harness adds nothing to the prompt.
- **Honest denominators:** failures stay in the answerable denominator; result sets are normalised
  (values rounded to 6 places, dates as ISO days, rows sorted unless the question asks for an
  order) before they are compared with the gold result; each answerable question runs three times
  and agreement of the *results* is reported, never SQL-string equality.
- **Service errors are counted, not hidden:** a run the AI service refused (rate limit, timeout,
  unavailable) stays in the denominator as a failure, and the report counts them, so a run with
  many service errors is visibly not a fair measurement. ``--pause`` waits between runs to stay
  under a rate limit.
- **No tuning (POLICY E-4):** the harness only measures. The 80% execution-accuracy figure is a
  target the report compares against; it is not assumed.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import decimal
import json
import os
import statistics
import sys
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
GOLD_PATH = ROOT / "eval" / "gold" / "gold_set.json"
REPORTS = ROOT / "eval" / "reports"
sys.path.insert(0, str(ROOT / "backend"))

from app.llm import default_provider  # noqa: E402
from app.llm.mock import MockProvider  # noqa: E402
from app.llm.provider import LLMProvider, ProviderError  # noqa: E402
from app.pipeline import loader  # noqa: E402
from app.pipeline.history import recorded  # noqa: E402
from app.pipeline.question import MAX_ATTEMPTS, run_question  # noqa: E402
from app.pipeline.replay import LABELS, build_replay  # noqa: E402
from app.pipeline.storage import DATA_DIR_ENV  # noqa: E402
from app.pipeline.trust import STAGE_CHECKS  # noqa: E402

HARNESS_VERSION = 1
ACCURACY_TARGET = 0.80
RUNS_PER_ANSWERABLE = 3
# Reasons the pipeline retries on (H6). A compile failure ends the run and is not retried.
RECOVERABLE = {"plan_rejected", "plan_invalid", "query", "checks"}
# Warnings a gold case expects, by its case tag: these are not false positives.
EXPECTED_WARNINGS = {"empty-result": {"empty_result"}, "null": {"null_handling"}, "truncation": {"grouping_grain"}}
SERVICE_ERRORS = {"provider", "service_unavailable", "service_rate_limited", "service_not_configured"}
MODEL_ENV = "QUERIOUS_LLM_MODEL"


class CountingProvider(LLMProvider):
    """Counts model calls for one run. Passes prompts through unchanged (H4 is the pipeline's)."""

    def __init__(self, inner: LLMProvider):
        self.inner = inner
        self.model_name = inner.model_name
        self.calls = 0

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        return self.inner.complete_json(prompt, schema)


@dataclass
class Run:
    """One run of one question, read back from its audit events."""

    question_id: str
    state: str  # answered | empty | clarify | failed
    reason: str | None
    rows: list[list[Any]] | None
    columns: list[str]
    truncated: bool
    row_count: int
    attempts: int
    queries_run: int
    calls: int
    seconds: float
    support: str | None
    risk_class: str | None
    first_attempt_label: str | None
    first_attempt_reason: str | None
    warnings: list[str] = field(default_factory=list)
    mandatory_missing: list[str] = field(default_factory=list)
    follow_ups: int = 0
    replay_labels: list[str] = field(default_factory=list)
    checks_by_outcome: dict[str, int] = field(default_factory=dict)
    number_shown: bool = False


# --- normalisation -------------------------------------------------------------------------------

def _value(value: Any) -> Any:
    if isinstance(value, decimal.Decimal):
        value = float(value)
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()[:10]
    if isinstance(value, str) and len(value) >= 10 and value[4] == "-" and value[7] == "-":
        return value[:10]
    return value


def normalise(rows: list[list[Any]] | None, ordered: bool) -> list[list[Any]] | None:
    if rows is None:
        return None
    out = [[_value(v) for v in row] for row in rows]
    return out if ordered else sorted(out, key=lambda r: json.dumps(r, default=str))


# --- one run -------------------------------------------------------------------------------------

def _activate(gold: dict[str, Any], name: str) -> None:
    dataset = gold["datasets"][name]
    if name == "sample":
        loader.load_sample()
        return
    with (ROOT / dataset["path"] / "orders.csv").open("rb") as handle:
        loader.load_csv_upload(handle, "orders.csv")


def run_once(question: dict[str, Any], run_id: str, provider: LLMProvider, today: dt.date) -> Run:
    counting = CountingProvider(provider)
    started = time.perf_counter()
    outcome = run_question(run_id, question["question"], counting, today=today)
    seconds = time.perf_counter() - started
    stored = recorded(run_id)
    events = [s.event for s in stored]

    def last(kind: str, attempt: int | None = None):
        return next((e for e in reversed(events) if e.event_type == kind
                     and (attempt is None or e.attempt == attempt)), None)

    final = last("outcome")
    state = final.state if final is not None else "failed"
    answer = last("answer")
    released = answer.attempt if answer is not None else None
    trust = last("trust_assessment", released) if released else last("trust_assessment")
    risk = last("risk_classification", released) if released else last("risk_classification")
    outcomes = [e for e in events if e.event_type == "attempt_outcome"]
    checks = [e for e in events if e.event_type == "check_result" and (released is None or e.attempt == released)]
    mandatory_missing: list[str] = []
    if released and risk is not None:
        # Stage checks (schema validation, read-only safety, limits) are passed by reaching the
        # released stage; the result checks are recorded as check_result events.
        required = {c["check"] for c in risk.checks if c["applicable"] and c["mandatory"] and c["implemented"]
                    and c["check"] not in STAGE_CHECKS}
        mandatory_missing = sorted(required - {c.check for c in checks})
    replay = build_replay(stored)
    return Run(
        question_id=question["id"], state=state, reason=final.reason if final else "internal",
        rows=[list(r) for r in answer.rows] if answer is not None and answer.status == "answered" else
        ([] if answer is not None else None),
        columns=list(answer.columns) if answer is not None else [],
        truncated=bool(answer.truncated) if answer is not None else False,
        row_count=answer.row_count if answer is not None else 0,
        attempts=outcome.attempts, queries_run=outcome.queries_run, calls=counting.calls, seconds=seconds,
        support=trust.level if trust is not None else None,
        risk_class=risk.risk_class if risk is not None else None,
        first_attempt_label=outcomes[0].label if outcomes else None,
        first_attempt_reason=outcomes[0].reason if outcomes else None,
        warnings=sorted({c.check for c in checks if c.outcome == "warning"}),
        mandatory_missing=mandatory_missing,
        follow_ups=len(answer.follow_ups) if answer is not None else 0,
        replay_labels=[a["label"] for a in replay["attempts"]],
        checks_by_outcome=dict(Counter(c.outcome or ("passed" if c.passed else "failed") for c in checks)),
        number_shown=answer is not None and answer.status == "answered",
    )


def is_correct(question: dict[str, Any], run: Run) -> bool:
    gold = question.get("gold_result", {})
    if "scripted_responses" in question:
        return (run.state == "failed" and run.attempts == gold["attempts"]
                and run.number_shown == gold["number_shown"])
    if gold.get("truncated"):
        return run.state == "answered" and run.truncated and run.row_count == gold["row_count"]
    if run.state not in ("answered", "empty"):
        return False
    return normalise(run.rows, gold["ordered"]) == gold["rows"]


# --- the whole set -------------------------------------------------------------------------------

def _rate(num: int, den: int) -> dict[str, Any]:
    return {"numerator": num, "denominator": den, "rate": round(num / den, 4) if den else None}


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, round(p * (len(ordered) - 1))))
    return round(ordered[k], 3)


def evaluate(gold: dict[str, Any], provider_factory: Callable[[], LLMProvider], *, model: str,
             runs: int = RUNS_PER_ANSWERABLE, progress: Callable[[str], None] = lambda _: None,
             pause: float = 0.0) -> dict[str, Any]:
    """Run the gold set and build the report. Uses the active ``QUERIOUS_DATA_DIR``."""
    today = dt.date.fromisoformat(gold["evaluation_date"])
    results: dict[str, list[Run]] = defaultdict(list)
    provider = None
    for question in gold["questions"]:
        _activate(gold, question["dataset"])
        repeats = runs if question["label"] == "answerable" and "gold_plan" in question else 1
        for n in range(repeats):
            if "scripted_responses" in question:
                chosen: LLMProvider = MockProvider(list(question["scripted_responses"]), model_name="scripted-mock")
            else:
                provider = provider or provider_factory()
                chosen = provider
                if pause:
                    time.sleep(pause)  # stay under the model's rate limit (real runs only)
            run = run_once(question, f"eval-{question['id']}-{n + 1}", chosen, today)
            results[question["id"]].append(run)
            progress(f"{question['id']} run {n + 1}/{repeats}: {run.state}")
    return build_report(gold, results, model=model)


def _expected_warnings(question: dict[str, Any]) -> set[str]:
    return set().union(*(EXPECTED_WARNINGS.get(case, set()) for case in question.get("cases", [])))


def build_report(gold: dict[str, Any], results: dict[str, list[Run]], *, model: str) -> dict[str, Any]:
    questions = {q["id"]: q for q in gold["questions"]}
    first = {qid: runs[0] for qid, runs in results.items()}
    measured = [q for q in gold["questions"] if q["label"] == "answerable" and "gold_plan" in q]
    correct = {q["id"]: is_correct(q, first[q["id"]]) for q in measured}
    all_runs_correct = sum(is_correct(q, r) for q in measured for r in results[q["id"]])
    all_runs = sum(len(results[q["id"]]) for q in measured)
    accuracy = _rate(sum(correct.values()), len(measured))

    ambiguous = {q["id"] for q in gold["questions"] if q["label"] == "ambiguous"}
    clarified = {qid for qid, r in first.items() if r.state == "clarify"}
    tp = len(ambiguous & clarified)

    # Initially failed and recoverable: attempt 1 ended on a retry signal and a later attempt ran.
    initially_failed = [q for q in measured if first[q["id"]].first_attempt_label not in (None, "answer_released")
                        and first[q["id"]].first_attempt_reason in RECOVERABLE and first[q["id"]].attempts > 1]
    consistent = 0
    for q in measured:
        keys = {json.dumps(normalise(r.rows, q["gold_result"].get("ordered", False)), default=str)
                + r.state for r in results[q["id"]]}
        consistent += len(keys) == 1

    every = [r for runs in results.values() for r in runs]
    latencies = [r.seconds for r in every]
    calls = [r.calls for r in every]
    failed = [r for r in every if r.state == "failed"]
    unsupported = [q["id"] for q in gold["questions"] if q["label"] == "unsupported"]
    answered_runs = [r for r in every if r.state in ("answered", "empty")]
    correct_runs = [(q, r) for q in measured for r in results[q["id"]] if is_correct(q, r)]
    incorrect_answered = [(q, r) for q in measured for r in results[q["id"]]
                          if r.state in ("answered", "empty") and not is_correct(q, r)]

    checks_by_class: dict[str, Counter] = defaultdict(Counter)
    for r in answered_runs:
        checks_by_class[r.risk_class or "unknown"].update(r.checks_by_outcome)
    # The gold classes equal risk-policy-v1's output (owner decision (a) on #42, 2026-12-13), so an
    # agreement rate would be 100% by construction. They are used only to group checks; none is reported.

    fixture = {}
    for q in gold["questions"]:
        if q["dataset"] != "sample" or "scripted_responses" in q:
            r = first[q["id"]]
            fixture[q["id"]] = {"case": q["cases"], "passed": is_correct(q, r), "state": r.state,
                                "support": r.support, "warnings": r.warnings, "attempts": r.attempts,
                                "truncated": r.truncated}

    report = {
        "harness_version": HARNESS_VERSION,
        "run_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "model": model,
        "gold_set_version": gold["gold_set_version"],
        "evaluation_date": gold["evaluation_date"],
        "datasets": {k: v["version"] for k, v in gold["datasets"].items()},
        "runs_per_answerable_question": max((len(results[q["id"]]) for q in measured), default=0),
        "denominators": {"questions": len(gold["questions"]), "answerable_measured": len(measured),
                         "ambiguous": len(ambiguous), "unsupported": len(unsupported), "runs": len(every)},
        "execution_accuracy": {**accuracy, "over_all_runs": _rate(all_runs_correct, all_runs),
                               "target": ACCURACY_TARGET,
                               "target_met": accuracy["rate"] is not None and accuracy["rate"] >= ACCURACY_TARGET,
                               "note": "Measured on the first run of each answerable question; failures count "
                                       "as incorrect. Compared against the 80% target, not assumed (POLICY E-4)."},
        "clarification": {"precision": _rate(tp, len(clarified)), "recall": _rate(tp, len(ambiguous)),
                          "ran_nothing_before_choice": all(first[q].queries_run == 0 for q in clarified)},
        "correction_success": {**_rate(sum(correct[q["id"]] for q in initially_failed), len(initially_failed)),
                               "questions": [q["id"] for q in initially_failed]},
        "repeated_run_consistency": {**_rate(consistent, len(measured)),
                                     "note": "Agreement of normalised results across runs, not SQL text."},
        "latency_seconds": {"median": round(statistics.median(latencies), 3) if latencies else None,
                            "p90": _percentile(latencies, 0.9)},
        "model_calls_per_question": {"mean": round(statistics.mean(calls), 2) if calls else None,
                                     "median": statistics.median(calls) if calls else None},
        "attempts_used": dict(sorted(Counter(r.attempts for r in every).items())),
        "service_errors": {**_rate(sum(r.reason in SERVICE_ERRORS for r in every), len(every)),
                           "note": "Runs the AI service refused or did not answer. They stay in every "
                                   "denominator as failures; a high count means the run is not a fair measurement."},
        "honest_failure": {"failed_runs_without_a_number": _rate(sum(not r.number_shown for r in failed), len(failed)),
                           "unsupported_refused": _rate(sum(first[q].state == "failed" for q in unsupported),
                                                        len(unsupported))},
        "mandatory_check_coverage": _rate(sum(not r.mandatory_missing for r in answered_runs), len(answered_runs)),
        "warning_false_positives": _rate(sum(bool(set(r.warnings) - _expected_warnings(q)) for q, r in correct_runs),
                                         len(correct_runs)),
        "incorrect_high_support": _rate(sum(r.support == "high" for _, r in incorrect_answered),
                                        len(incorrect_answered)),
        "acceptance": {
            "RC-17 support levels (answered runs)": dict(Counter(r.support or "none" for r in answered_runs)),
            "RC-18 risk classes (answered runs)": dict(Counter(r.risk_class or "unknown" for r in answered_runs)),
            "RC-19 checks by risk class": {k: dict(v) for k, v in sorted(checks_by_class.items())},
            "RC-20 clarified before running": _rate(sum(first[q].queries_run == 0 for q in clarified), len(clarified)),
            "RC-21 answers with follow-ups (at most 3)": _rate(sum(0 < r.follow_ups <= 3 for r in answered_runs),
                                                             len(answered_runs)),
            "RC-22 attempts with a replay label": _rate(
                sum(label in LABELS for r in every for label in r.replay_labels),
                sum(len(r.replay_labels) for r in every)),
            "fixture cases": fixture,
        },
        "max_attempts": MAX_ATTEMPTS,
        "per_question": [{"id": qid, "label": questions[qid]["label"], "correct": correct.get(qid),
                          "states": [r.state for r in runs], "support": runs[0].support,
                          "attempts": [r.attempts for r in runs], "calls": [r.calls for r in runs]}
                         for qid, runs in results.items()],
    }
    return report


# --- the report ----------------------------------------------------------------------------------

def _pct(rate: dict[str, Any]) -> str:
    if rate["denominator"] == 0:
        return "n/a (0 of 0)"
    return f"{rate['rate'] * 100:.1f}% ({rate['numerator']} of {rate['denominator']})"


def to_markdown(report: dict[str, Any]) -> str:
    acc = report["execution_accuracy"]
    a = report["acceptance"]
    lines = [
        f"# Querious evaluation report ({report['run_at'][:10]})",
        "",
        f"- Model: `{report['model']}`; gold set v{report['gold_set_version']}; evaluation date {report['evaluation_date']}; "
        f"harness v{report['harness_version']}.",
        f"- Denominators: {report['denominators']['questions']} questions; {report['denominators']['answerable_measured']} "
        f"answerable measured ({report['runs_per_answerable_question']} runs each); {report['denominators']['ambiguous']} "
        f"ambiguous; {report['denominators']['unsupported']} unsupported; {report['denominators']['runs']} runs in all.",
        "",
        "## Headline",
        "",
        f"- **Execution accuracy: {_pct(acc)}** against a target of {acc['target'] * 100:.0f}%: "
        f"{'target met' if acc['target_met'] else 'target not met'}. {acc['note']}",
        f"- Over all runs: {_pct(acc['over_all_runs'])}.",
        "",
        "## Measures",
        "",
        "| Measure | Result |",
        "|---|---|",
        f"| Clarification precision | {_pct(report['clarification']['precision'])} |",
        f"| Clarification recall | {_pct(report['clarification']['recall'])} |",
        f"| Correction success (initially failed, recoverable) | {_pct(report['correction_success'])} |",
        f"| Repeated-run consistency (results agree) | {_pct(report['repeated_run_consistency'])} |",
        f"| Latency median / p90 (s) | {report['latency_seconds']['median']} / {report['latency_seconds']['p90']} |",
        f"| Model calls per question, mean / median | {report['model_calls_per_question']['mean']} / "
        f"{report['model_calls_per_question']['median']} |",
        f"| Attempts used (attempts: runs) | {report['attempts_used']} |",
        f"| Runs with an AI service error (kept as failures) | {_pct(report['service_errors'])} |",
        f"| Failed runs showing no number | {_pct(report['honest_failure']['failed_runs_without_a_number'])} |",
        f"| Unsupported questions refused | {_pct(report['honest_failure']['unsupported_refused'])} |",
        f"| Mandatory-check coverage (answered runs) | {_pct(report['mandatory_check_coverage'])} |",
        f"| Warning false positives (correct runs with a warning the case does not expect) | {_pct(report['warning_false_positives'])} |",
        f"| Incorrect answers with High support (RISK-04) | {_pct(report['incorrect_high_support'])} |",
        "",
        "## Acceptance fixtures (RC-17 to RC-22)",
        "",
        f"- RC-17 support levels on answered runs: {a['RC-17 support levels (answered runs)']}",
        f"- RC-18 risk classes on answered runs: {a['RC-18 risk classes (answered runs)']} (no agreement figure: "
        "the gold classes are the fixed policy's own output)",
        f"- RC-19 check outcomes by risk class: {a['RC-19 checks by risk class']}",
        f"- RC-20 clarified before anything ran: {_pct(a['RC-20 clarified before running'])}",
        f"- RC-21 answers with one to three follow-ups: {_pct(a['RC-21 answers with follow-ups (at most 3)'])}",
        f"- RC-22 attempts with a replay label: {_pct(a['RC-22 attempts with a replay label'])}",
        "",
        "| Fixture case | Passed | State | Support | Warnings | Attempts |",
        "|---|---|---|---|---|---|",
        *[f"| {qid} ({', '.join(f['case'])}) | {'yes' if f['passed'] else 'no'} | {f['state']} | {f['support']} | "
          f"{', '.join(f['warnings']) or 'none'} | {f['attempts']} |" for qid, f in a["fixture cases"].items()],
        "",
        "## Per question",
        "",
        "| Question | Label | Correct (first run) | States | Support | Attempts | Calls |",
        "|---|---|---|---|---|---|---|",
        *[f"| {p['id']} | {p['label']} | {'' if p['correct'] is None else ('yes' if p['correct'] else 'no')} | "
          f"{', '.join(p['states'])} | {p['support']} | {p['attempts']} | {p['calls']} |" for p in report["per_question"]],
        "",
        "Passing checks shows the steps worked, not that the meaning or the data is right (POLICY E-1).",
        "",
    ]
    return "\n".join(lines)


def save(report: dict[str, Any], folder: Path = REPORTS) -> tuple[Path, Path]:
    folder.mkdir(parents=True, exist_ok=True)
    safe_model = "".join(c if c.isalnum() or c in "._-" else "_" for c in report["model"])
    stem = f"{report['run_at'][:10]}_{safe_model}"
    json_path, md_path = folder / f"{stem}.json", folder / f"{stem}.md"
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    md_path.write_text(to_markdown(report), encoding="utf-8")
    return json_path, md_path


@contextlib.contextmanager
def isolated_data_dir():
    """A throwaway data folder for this run, so the app's dataset and audit log are untouched."""
    previous = os.environ.get(DATA_DIR_ENV)
    with tempfile.TemporaryDirectory(prefix="querious-eval-") as folder:
        os.environ[DATA_DIR_ENV] = folder
        try:
            yield Path(folder)
        finally:
            if previous is None:
                os.environ.pop(DATA_DIR_ENV, None)
            else:
                os.environ[DATA_DIR_ENV] = previous


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Querious gold set and write a report.")
    parser.add_argument("--model", help=f"model name for this run (otherwise {MODEL_ENV})")
    parser.add_argument("--runs", type=int, default=RUNS_PER_ANSWERABLE, help="runs per answerable question")
    parser.add_argument("--gold", type=Path, default=GOLD_PATH, help="gold set file")
    parser.add_argument("--out", type=Path, default=REPORTS, help="report folder")
    parser.add_argument("--pause", type=float, default=0.0, help="seconds to wait before each real model run")
    args = parser.parse_args(argv)
    if args.model:
        os.environ[MODEL_ENV] = args.model
    model = os.environ.get(MODEL_ENV, "")
    if not model:
        parser.error(f"set --model or {MODEL_ENV}")
    gold = json.loads(args.gold.read_text(encoding="utf-8"))
    try:
        with isolated_data_dir():
            report = evaluate(gold, default_provider, model=model, runs=args.runs, pause=args.pause,
                              progress=lambda line: print(line, flush=True))
    except ProviderError as exc:  # e.g. no key set; the message is fixed text and never holds the key
        print(f"Cannot run the evaluation: {exc}", file=sys.stderr)
        return 2
    json_path, md_path = save(report, args.out)
    acc = report["execution_accuracy"]
    full = md_path.resolve()
    shown = full.relative_to(ROOT) if full.is_relative_to(ROOT) else full
    print(f"Execution accuracy {_pct(acc)} (target {ACCURACY_TARGET:.0%}). Report: {shown}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
