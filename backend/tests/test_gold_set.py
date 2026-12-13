"""Issue #42 (TMP-33): the frozen sample dataset and the gold question set in ``eval/gold``.

US-13, OQ-03; POLICY D-3, E-4; H4. The set is owner-labelled (OD-3). These tests check its shape,
that the datasets are the frozen versions, that every gold plan is valid IR that passes the
validator, and that each gold result is what the independent script recomputes from the CSVs.
No model is called.
"""

from __future__ import annotations

import datetime as dt
import decimal
import hashlib
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from app.pipeline import loader
from app.pipeline.compiler import compile_plan
from app.pipeline.executor import ROW_LIMIT, run_select
from app.pipeline.ir import QueryPlan
from app.pipeline.risk import classify
from app.pipeline.validator import validate_plan

ROOT = Path(__file__).resolve().parents[2]
GOLD_DIR = ROOT / "eval" / "gold"
GOLD = json.loads((GOLD_DIR / "gold_set.json").read_text(encoding="utf-8"))
QUESTIONS = GOLD["questions"]
TODAY = dt.date.fromisoformat(GOLD["evaluation_date"])
PLANNED = [q for q in QUESTIONS if "gold_plan" in q]
LABELS = {"answerable", "ambiguous", "unsupported"}
REQUIRED_CASES = {"missing-column", "date-boundary", "null", "join-multiplication", "empty-result",
                  "truncation", "correction-limit"}


# --- the question file ---------------------------------------------------------------------------

def test_the_set_has_40_to_50_labelled_questions_with_unique_ids() -> None:
    ids = [q["id"] for q in QUESTIONS]
    assert 40 <= len(QUESTIONS) <= 50
    assert ids == [f"G{n:02d}" for n in range(1, len(QUESTIONS) + 1)]
    assert {q["label"] for q in QUESTIONS} == LABELS
    assert Counter(q["label"] for q in QUESTIONS) == {"answerable": 34, "ambiguous": 5, "unsupported": 7}


def test_every_question_has_its_required_fields() -> None:
    for q in QUESTIONS:
        assert q["question"].strip() and q["expected"].strip() and q["cases"], q["id"]
        assert q["dataset"] in GOLD["datasets"], q["id"]
        if q["label"] == "answerable":
            assert "gold_result" in q, q["id"]
            assert ("gold_plan" in q) != ("scripted_responses" in q), q["id"]
            if "gold_plan" in q:
                assert q["risk_class"] in ("low", "medium", "high"), q["id"]
        else:
            assert "gold_plan" not in q and "gold_result" not in q, q["id"]


def test_the_set_covers_every_required_case() -> None:
    assert REQUIRED_CASES <= {case for q in QUESTIONS for case in q["cases"]}


def test_the_evaluation_date_is_fixed() -> None:
    assert GOLD["evaluation_date"] == "2026-06-01"


# --- frozen, synthetic datasets (D-3) ------------------------------------------------------------

@pytest.mark.parametrize("name", sorted(GOLD["datasets"]))
def test_each_dataset_is_the_frozen_version(name: str) -> None:
    dataset = GOLD["datasets"][name]
    assert dataset["version"]
    for file, digest in dataset["files"].items():
        data = (ROOT / dataset["path"] / file).read_bytes().replace(b"\r\n", b"\n")  # CRLF or LF checkout
        assert "sha256:" + hashlib.sha256(data).hexdigest() == digest, f"{name}/{file} changed"


def test_the_frozen_sample_is_the_one_the_app_loads() -> None:
    assert ROOT / GOLD["datasets"]["sample"]["path"] == Path(loader.__file__).parent / "sample_data"


def test_the_fixtures_are_regenerated_exactly_by_their_script(tmp_path) -> None:
    """Runs the generator as a script on a copy (nothing imports ``eval/``, ARCHITECTURE §4)."""
    import shutil

    script = tmp_path / "make_fixtures.py"
    shutil.copy(GOLD_DIR / "fixtures" / "make_fixtures.py", script)
    done = subprocess.run([sys.executable, "-I", str(script)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    for name in ("null_amounts", "many_orders"):
        fresh = (tmp_path / name / "orders.csv").read_text(encoding="utf-8")
        assert (GOLD_DIR / "fixtures" / name / "orders.csv").read_text(encoding="utf-8") == fresh


# --- gold results are recomputed independently ---------------------------------------------------

def test_the_independent_script_recomputes_every_gold_result() -> None:
    done = subprocess.run([sys.executable, "-I", str(GOLD_DIR / "recompute.py")], capture_output=True, text=True,
                          cwd=ROOT, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "recompute: OK" in done.stdout


def test_the_independent_script_uses_no_querious_code() -> None:
    source = (GOLD_DIR / "recompute.py").read_text(encoding="utf-8")
    imports = re.findall(r"^\s*(?:from|import)\s+([\w.]+)", source, flags=re.M)
    assert not [m for m in imports if m.split(".")[0] in ("app", "duckdb", "sqlglot", "pydantic")]
    assert set(m.split(".")[0] for m in imports) <= {"__future__", "csv", "datetime", "hashlib", "json", "sys",
                                                     "collections", "pathlib", "typing"}


def test_the_owner_approved_figures_are_in_the_gold_results() -> None:
    by_id = {q["id"]: q for q in QUESTIONS}
    assert by_id["G01"]["gold_result"]["rows"] == [[80]]
    assert by_id["G02"]["gold_result"]["rows"] == [[14224.55]]
    assert by_id["G08"]["gold_result"]["rows"] == [[10]]
    assert by_id["G12"]["gold_result"]["rows"] == [[0]]
    assert by_id["G44"]["gold_result"]["rows"] == [[535.25]]
    assert [row[1] for row in by_id["G04"]["gold_result"]["rows"]] == [3, 5, 3, 9, 2, 4, 5, 8, 4, 5, 5, 4]


# --- gold plans are valid and give the gold result -----------------------------------------------

def _activate(name: str) -> None:
    if name == "sample":
        loader.load_sample()
        return
    with (ROOT / GOLD["datasets"][name]["path"] / "orders.csv").open("rb") as handle:
        loader.load_csv_upload(handle, "orders.csv")


def _value(value):
    if isinstance(value, decimal.Decimal):
        value = float(value)
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()[:10]
    return value


def test_the_correction_limit_case_scripts_three_plans_that_fail_validation() -> None:
    from app.pipeline.validator import PlanValidationError

    case = next(q for q in QUESTIONS if "correction-limit" in q["cases"])
    assert case["gold_result"] == {"state": "failed", "attempts": 3, "number_shown": False}
    _activate(case["dataset"])
    summary, semantic = loader.active_dataset(), loader.active_semantic_layer()
    plans = case["scripted_responses"][1:]
    assert len(plans) == 3
    for plan in plans:
        with pytest.raises(PlanValidationError):
            validate_plan(plan, summary.tables, semantic)


def test_the_correction_limit_case_ends_as_its_gold_result() -> None:
    """G46 end to end: the scripted mock's three invalid plans give an honest failure, no number."""
    from app.llm.mock import MockProvider
    from app.pipeline.question import run_question

    case = next(q for q in QUESTIONS if "correction-limit" in q["cases"])
    _activate(case["dataset"])
    outcome = run_question("gold-g46", case["question"], MockProvider(list(case["scripted_responses"])), today=TODAY)
    assert outcome.answer is None and outcome.failure is not None
    assert outcome.attempts == case["gold_result"]["attempts"] == 3


@pytest.mark.parametrize("q", PLANNED, ids=[q["id"] for q in PLANNED])
def test_each_gold_plan_is_valid_and_gives_the_gold_result(q) -> None:
    QueryPlan.model_validate(q["gold_plan"])  # valid IR
    _activate(q["dataset"])
    summary, semantic = loader.active_dataset(), loader.active_semantic_layer()
    validated = validate_plan(q["gold_plan"], summary.tables, semantic)  # passes the validator
    assert classify(validated, tables=summary.tables).risk_class == q["risk_class"]
    result = run_select(compile_plan(validated, semantic, today=TODAY).sql)
    gold = q["gold_result"]
    if gold.get("truncated"):
        assert result.truncated and len(result.rows) == ROW_LIMIT == gold["row_count"]
        return
    rows = [[_value(v) for v in row] for row in result.rows]
    if not gold["ordered"]:
        rows = sorted(rows, key=json.dumps)
    assert list(result.columns) == gold["columns"]
    assert rows == gold["rows"]
