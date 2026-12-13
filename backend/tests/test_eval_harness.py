"""Issue #7 (TMP-34): the evaluation harness, with the mock provider and a tiny question set.

US-13; AR-11 (no real model call here, ever); H13 (calls go through the provider interface);
POLICY E-4 (accuracy is measured against the target, not assumed).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from app.llm.mock import MockProvider
from app.pipeline.storage import DATA_DIR_ENV

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "eval"))
import run_eval  # noqa: E402

GOLD = json.loads((ROOT / "eval/gold/gold_set.json").read_text(encoding="utf-8"))
BY_ID = {q["id"]: q for q in GOLD["questions"]}
CLEAR = {"ambiguous": False, "alternatives": []}
_YEAR = {"kind": "between", "column": {"table": "orders", "column": "order_date"},
         "low": "2025-01-01", "high": "2025-12-31"}
_TOTAL = {"kind": "aggregate", "function": "sum", "column": {"table": "orders", "column": "amount"},
          "alias": "total amount"}
AMBIGUOUS = {"ambiguous": True, "alternatives": [
    {"source_table": "orders", "joins": ["orders_to_customers"], "measure": _TOTAL,
     "group_by": [{"table": "customers", "column": column}], "time_period": _YEAR}
    for column in ("city", "segment")]}
WRONG_G02 = {**BY_ID["G02"]["gold_plan"], "filters": []}  # forgets "completed": a wrong answer

REPORT_KEYS = {"harness_version", "run_at", "model", "gold_set_version", "evaluation_date", "datasets",
               "runs_per_answerable_question", "denominators", "execution_accuracy", "clarification",
               "correction_success", "repeated_run_consistency", "latency_seconds", "model_calls_per_question",
               "attempts_used", "honest_failure", "mandatory_check_coverage", "warning_false_positives",
               "incorrect_high_support", "acceptance", "max_attempts", "per_question", "service_errors"}


def tiny_gold(*ids: str) -> dict:
    return {**GOLD, "questions": [BY_ID[i] for i in ids]}


def run(gold: dict, responses: list, runs: int = 3) -> dict:
    mock = MockProvider(responses, model_name="mock-model")
    return run_eval.evaluate(gold, lambda: mock, model="mock-model", runs=runs)


@pytest.fixture
def report():
    # G01 answerable (3 runs), G02 answerable but planned wrong once, G14 ambiguous, G17 unsupported,
    # G46 scripted correction limit, G44 blank-value fixture.
    responses = ([CLEAR, BY_ID["G01"]["gold_plan"]] * 3
                 + [CLEAR, WRONG_G02, CLEAR, BY_ID["G02"]["gold_plan"], CLEAR, BY_ID["G02"]["gold_plan"]]
                 + [AMBIGUOUS]
                 + [CLEAR, BY_ID["G44"]["gold_plan"]] * 3)
    return run(tiny_gold("G01", "G02", "G14", "G17", "G46", "G44"), responses)


def test_the_report_has_every_field_and_its_denominators(report) -> None:
    assert set(report) == REPORT_KEYS
    assert report["model"] == "mock-model" and report["evaluation_date"] == "2026-06-01"
    assert report["denominators"] == {"questions": 6, "answerable_measured": 3, "ambiguous": 1,
                                      "unsupported": 1, "runs": 12}
    assert report["runs_per_answerable_question"] == 3


def test_failures_and_wrong_answers_stay_in_the_answerable_denominator(report) -> None:
    acc = report["execution_accuracy"]
    assert (acc["numerator"], acc["denominator"]) == (2, 3)  # G02's first run was wrong
    assert acc["over_all_runs"] == {"numerator": 8, "denominator": 9, "rate": round(8 / 9, 4)}
    assert acc["target"] == 0.8 and acc["target_met"] is False  # measured, not assumed (E-4)


def test_repeated_runs_compare_results_not_sql(report) -> None:
    consistency = report["repeated_run_consistency"]
    assert (consistency["numerator"], consistency["denominator"]) == (2, 3)  # G02 disagreed across runs


def test_clarification_precision_and_recall(report) -> None:
    clar = report["clarification"]
    assert clar["precision"]["numerator"] == clar["precision"]["denominator"] == 1
    assert clar["recall"]["numerator"] == clar["recall"]["denominator"] == 1
    assert clar["ran_nothing_before_choice"] is True


def test_honest_failure_and_the_correction_limit_fixture(report) -> None:
    assert report["honest_failure"]["unsupported_refused"]["rate"] == 1.0
    assert report["honest_failure"]["failed_runs_without_a_number"]["rate"] == 1.0
    fixture = report["acceptance"]["fixture cases"]
    assert fixture["G46"]["passed"] and fixture["G46"]["attempts"] == 3
    assert fixture["G44"]["passed"] and fixture["G44"]["warnings"] == ["null_handling"]  # the blank-values warning


def test_latency_calls_attempts_checks_and_support_are_reported(report) -> None:
    assert report["latency_seconds"]["median"] is not None and report["latency_seconds"]["p90"] is not None
    assert report["model_calls_per_question"]["mean"] > 0
    assert sum(report["attempts_used"].values()) == 12
    assert report["mandatory_check_coverage"]["rate"] == 1.0
    assert set(report["acceptance"]["RC-18 risk classes (answered runs)"]) <= {"low", "medium", "high"}
    assert not any("agree" in name for name in report["acceptance"])  # owner decision (a) on #42
    assert report["acceptance"]["RC-19 checks by risk class"]
    assert report["acceptance"]["RC-22 attempts with a replay label"]["rate"] == 1.0
    assert report["acceptance"]["RC-20 clarified before running"] == {"numerator": 1, "denominator": 1, "rate": 1.0}
    rc21 = report["acceptance"]["RC-21 answers with follow-ups (at most 3)"]
    assert rc21["denominator"] > 0 and 0 <= rc21["numerator"] <= rc21["denominator"]
    assert set(report["acceptance"]["RC-17 support levels (answered runs)"]) <= {"high", "medium", "low"}
    assert report["incorrect_high_support"]["denominator"] == 1  # G02's wrong first run


def test_service_errors_are_counted_and_stay_in_the_denominator() -> None:
    from app.llm.provider import ProviderError

    report = run(tiny_gold("G01"), [ProviderError("rate_limited", "slow down")] * 3, runs=3)
    assert report["service_errors"]["numerator"] == report["service_errors"]["denominator"] == 3
    assert (report["execution_accuracy"]["numerator"], report["execution_accuracy"]["denominator"]) == (0, 1)


def test_the_report_is_saved_with_date_model_and_denominators(report, tmp_path) -> None:
    json_path, md_path = run_eval.save(report, tmp_path)
    assert json_path.name.endswith("_mock-model.json") and md_path.suffix == ".md"
    saved = json.loads(json_path.read_text(encoding="utf-8"))
    assert saved["denominators"] == report["denominators"] and saved["model"] == "mock-model"
    text = md_path.read_text(encoding="utf-8")
    assert "Execution accuracy: 66.7% (2 of 3)** against a target of 80%: target not met" in text
    assert "Clarification precision" in text and "Incorrect answers with High support" in text


def test_the_run_uses_a_throwaway_data_folder(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "app-data"))
    with run_eval.isolated_data_dir() as folder:
        import os

        assert os.environ[DATA_DIR_ENV] == str(folder) != str(tmp_path / "app-data")
    assert os.environ[DATA_DIR_ENV] == str(tmp_path / "app-data")
    assert not (tmp_path / "app-data").exists()  # the app's data folder was never touched


def test_the_model_comes_from_configuration(monkeypatch) -> None:
    monkeypatch.delenv(run_eval.MODEL_ENV, raising=False)
    with pytest.raises(SystemExit):
        run_eval.main([])  # no model configured: refuses before any call


def test_nothing_in_the_app_imports_the_harness() -> None:
    for path in (ROOT / "backend/app").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "run_eval" not in text and "import eval" not in text and "from eval" not in text, path


def test_the_api_key_never_appears_in_output_logs_or_the_report(tmp_path, monkeypatch, capsys, caplog) -> None:
    """POLICY D-2: a real-provider run (fake transport, no network) never prints, logs or saves the key."""
    import logging

    from app.llm.gemini import API_KEY_ENV, GeminiProvider, HttpResponse
    from app.llm.gemini import MODEL_ENV as PROVIDER_MODEL_ENV

    key = "test-key-must-never-be-printed-7f3a"
    sent = []

    def transport(url, headers, body, timeout):
        sent.append(headers.get("x-goog-api-key"))
        return HttpResponse(429, f'{{"error": "quota for {key}"}}'.encode())  # a refusal that echoes the key

    monkeypatch.setenv(API_KEY_ENV, key)
    monkeypatch.setenv(PROVIDER_MODEL_ENV, "gemini-test")  # main() sets it; monkeypatch restores it
    monkeypatch.setattr(run_eval, "default_provider", lambda: GeminiProvider.from_env(transport=transport))
    gold_path = tmp_path / "gold.json"
    gold_path.write_text(json.dumps({**GOLD, "questions": [BY_ID["G01"], BY_ID["G14"]]}), encoding="utf-8")
    caplog.set_level(logging.DEBUG)

    assert run_eval.main(["--model", "gemini-test", "--runs", "1", "--gold", str(gold_path),
                          "--out", str(tmp_path / "out")]) == 0

    printed = capsys.readouterr()
    saved = [p.read_text(encoding="utf-8") for p in (tmp_path / "out").iterdir()]
    assert sent and set(sent) == {key}  # the key went only into the request header
    assert len(saved) == 2
    for text in (printed.out, printed.err, caplog.text, *saved):
        assert key not in text


def test_correction_success_counts_a_recoverable_first_failure_that_is_corrected() -> None:
    """Attempt 1's plan is rejected (a retry signal, H6); attempt 2 gives the gold answer."""
    bad = BY_ID["G46"]["scripted_responses"][1]  # groups by customers.region, which does not exist
    report = run(tiny_gold("G01"), [CLEAR, bad, BY_ID["G01"]["gold_plan"]], runs=1)
    assert report["correction_success"]["questions"] == ["G01"]
    assert (report["correction_success"]["numerator"], report["correction_success"]["denominator"]) == (1, 1)
    assert report["per_question"][0]["attempts"] == [2]


def test_a_failure_that_is_not_retried_is_not_a_correction_case() -> None:
    """G46 ends after three invalid plans and is not measured; an unretried failure is not recoverable."""
    report = run(tiny_gold("G01"), [CLEAR, BY_ID["G01"]["gold_plan"]], runs=1)
    assert report["correction_success"]["denominator"] == 0


def test_expected_warnings_are_not_false_positives(report) -> None:
    """G44's blank-value warning is what its gold case expects (null), so it is not a false positive."""
    g44 = report["acceptance"]["fixture cases"]["G44"]
    assert g44["passed"] and "null_handling" in g44["warnings"]
    assert report["warning_false_positives"]["numerator"] == 0
    assert report["warning_false_positives"]["denominator"] > 0


def test_a_missing_key_stops_the_run_with_a_message_and_no_traceback(tmp_path, monkeypatch, capsys) -> None:
    from app.llm.gemini import API_KEY_ENV, GeminiProvider

    monkeypatch.delenv(API_KEY_ENV, raising=False)
    monkeypatch.setenv(run_eval.MODEL_ENV, "gemini-test")
    monkeypatch.setattr(run_eval, "default_provider", GeminiProvider.from_env)
    gold_path = tmp_path / "gold.json"
    gold_path.write_text(json.dumps(tiny_gold("G01")), encoding="utf-8")
    assert run_eval.main(["--runs", "1", "--gold", str(gold_path), "--out", str(tmp_path / "out")]) == 2
    err = capsys.readouterr().err
    assert "Cannot run the evaluation" in err and API_KEY_ENV in err and "Traceback" not in err
    assert not (tmp_path / "out").exists()
