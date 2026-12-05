"""Issue #21 (TMP-12): the safe executor: gate, timeout, row limit, typed errors (RC-01, RC-10, RC-23; H3)."""

from __future__ import annotations

import ast
import datetime as dt
import time
from io import BytesIO
from pathlib import Path

import duckdb
import pytest

from app.pipeline import compiler, executor, ir, loader, sql_gate
from app.pipeline.executor import (
    ROW_LIMIT,
    TIMEOUT_SECONDS,
    NoActiveDatasetError,
    QueryDatabaseError,
    QueryError,
    QueryResult,
    QueryTimeoutError,
    UnsafeSQLError,
    run_helper_select,
    run_select,
)
from app.pipeline.validator import validate_plan

APP = Path(__file__).resolve().parents[1] / "app"

# A self-join that DuckDB needs far longer than 16 seconds for (9e10 row pairs).
SLOW_QUERY = 'SELECT count(*) FROM "big" AS a, "big" AS b WHERE (a.i * b.i) % 7 = 3'


@pytest.fixture
def sales(data_dir: Path) -> Path:
    loader.load_csv_upload(BytesIO(b"region,units\nNorth,12\nSouth,7\n"), "sales.csv")
    return data_dir / "active_dataset.duckdb"


@pytest.fixture
def big(tmp_path: Path) -> Path:
    """A synthetic dataset file with one 300,000-row table, closed before the test runs."""
    path = tmp_path / "big.duckdb"
    connection = duckdb.connect(str(path))
    try:
        connection.execute('CREATE TABLE "big" AS SELECT range AS i FROM range(300000)')
    finally:
        connection.close()
    return path


# --- read-only ---------------------------------------------------------------------------

def test_write_attempt_fails_and_the_dataset_is_unchanged(sales: Path) -> None:
    before = sales.read_bytes()
    with pytest.raises(UnsafeSQLError):
        run_select("INSERT INTO sales VALUES ('West', 1)")
    # Behind the gate, the connection itself is read-only too (Issue #4).
    connection = executor.connect_read_only()
    try:
        with pytest.raises(duckdb.Error):
            connection.execute("INSERT INTO sales VALUES ('West', 1)").fetchall()
    finally:
        connection.close()
    assert sales.read_bytes() == before
    assert run_select("SELECT count(*) FROM sales").rows == [(2,)]


def test_a_select_runs_and_returns_columns_rows_and_counts(sales: Path) -> None:
    result = run_select('SELECT "region", "units" FROM "sales" ORDER BY "units" DESC')
    assert result == QueryResult(columns=("region", "units"), rows=[("North", 12), ("South", 7)],
                                 row_count=2, truncated=False, elapsed_ms=result.elapsed_ms,
                                 purpose="answer")


def test_no_dataset_is_a_typed_error(data_dir: Path) -> None:
    with pytest.raises(NoActiveDatasetError):
        run_select("SELECT 1")


# --- the single safety gate --------------------------------------------------------------

REFUSED = [
    "SELECT 1; SELECT 2",
    "SELECT count(*) FROM sales; DROP TABLE sales",
    "SELECT * FROM sales; --",
    "INSERT INTO sales VALUES ('West', 1)",
    "UPDATE sales SET units = 0",
    "DELETE FROM sales",
    "DROP TABLE sales",
    "ALTER TABLE sales ADD COLUMN extra INTEGER",
    "CREATE TABLE extra AS SELECT 1",
    "TRUNCATE sales",
    # TEMP objects (owner decision 2A on #4): allowed by a read-only connection, refused here.
    "CREATE TEMP TABLE x AS SELECT 1",
    "CREATE TEMPORARY TABLE x (a INTEGER)",
    "CREATE TEMP VIEW v AS SELECT 1",
    "CREATE TEMP MACRO m(a) AS a",
    "COPY sales TO 'out.csv'",
    "ATTACH 'other.duckdb' AS other",
    "INSTALL httpfs",
    "PRAGMA enable_profiling",
    "SET threads = 1",
    "SELECT * INTO x FROM sales",
    # Reading anything but the dataset's own tables.
    "SELECT * FROM read_csv('other.csv')",
    "SELECT * FROM read_parquet('x.parquet')",
    "SELECT * FROM 'other.csv'",
    "SELECT * FROM range(10)",
    "SELECT * FROM query('DROP TABLE sales')",
    "SELECT read_text('notes.txt')",
    "SELECT * FROM glob('*')",
    "SELECT getenv('HOME')",
    "SELECT * FROM other.main.sales",
    "",
    "SELECT FROM WHERE (",
]


@pytest.mark.parametrize("sql", REFUSED)
@pytest.mark.parametrize("entry", [run_select, run_helper_select])
def test_gate_refuses_before_anything_runs(sales: Path, execution_spy, entry, sql: str) -> None:
    before = sales.read_bytes()
    with pytest.raises(UnsafeSQLError):
        entry(sql)
    assert [p for p, _ in execution_spy.statements] == ["answer" if entry is run_select else "helper"]
    assert execution_spy.connections == []  # refused before a connection was opened
    assert sales.read_bytes() == before


def test_temp_table_is_refused_and_never_created(sales: Path) -> None:
    with pytest.raises(UnsafeSQLError, match="CREATE"):
        run_select("CREATE TEMP TABLE scratch AS SELECT 1 AS a")
    connection = executor.connect_read_only()
    try:
        names = connection.execute("SELECT table_name FROM information_schema.tables").fetchall()
    finally:
        connection.close()
    assert names == [("sales",)]


def test_compiler_and_executor_share_one_gate() -> None:
    assert compiler.check_read_only_select is sql_gate.check_read_only_select
    assert executor.check_read_only_select is sql_gate.check_read_only_select
    assert compiler.UnsafeSQLError is executor.UnsafeSQLError is sql_gate.UnsafeSQLError


# --- timeout -----------------------------------------------------------------------------

def test_slow_query_is_stopped_at_the_timeout_with_a_typed_error(big: Path) -> None:
    started = time.monotonic()
    with pytest.raises(QueryTimeoutError) as exc:
        run_select(SLOW_QUERY, path=big, timeout=0.5)
    elapsed = time.monotonic() - started
    assert exc.value.kind == "timeout" and exc.value.seconds == 0.5
    assert isinstance(exc.value, QueryError)
    assert 0.4 < elapsed < 5


@pytest.mark.slow
def test_a_16_second_query_is_stopped_by_the_15_second_default(big: Path) -> None:
    # The real limit, not a shortened one. Local only (pytest -m slow).
    started = time.monotonic()
    with pytest.raises(QueryTimeoutError) as exc:
        run_select(SLOW_QUERY, path=big)
    elapsed = time.monotonic() - started
    assert exc.value.seconds == TIMEOUT_SECONDS == 15
    assert 15 <= elapsed < 16


def test_limits_can_be_tightened_but_never_loosened(big: Path, monkeypatch) -> None:
    started = time.monotonic()
    with pytest.raises(QueryTimeoutError) as exc:
        run_select(SLOW_QUERY, path=big, timeout=0.3)
    assert exc.value.seconds == 0.3 and time.monotonic() - started < 5
    result = run_select('SELECT "i" FROM "big"', path=big, row_limit=10**9)
    assert result.row_count == ROW_LIMIT and result.truncated
    # A longer timeout request is capped at 15 s; checked without waiting 15 s.
    calls: list[float] = []

    class Timer:
        daemon = False

        def __init__(self, seconds, _):
            calls.append(seconds)

        def start(self): ...
        def cancel(self): ...

    monkeypatch.setattr(executor.threading, "Timer", Timer)
    run_select('SELECT 1 FROM "big" LIMIT 1', path=big, timeout=3600)
    assert calls == [TIMEOUT_SECONDS]


def test_a_fresh_connection_after_a_timeout_works(big: Path) -> None:
    with pytest.raises(QueryTimeoutError):
        run_select(SLOW_QUERY, path=big, timeout=0.3)
    assert run_select('SELECT count(*) FROM "big"', path=big).rows == [(300000,)]


# --- row limit ---------------------------------------------------------------------------

def test_at_most_5000_rows_are_returned_and_truncation_is_recorded(big: Path) -> None:
    result = run_select('SELECT "i" FROM "big" ORDER BY "i"', path=big)
    assert ROW_LIMIT == 5000 == ir.MAX_TOP_N
    assert len(result.rows) == result.row_count == 5000
    assert result.truncated is True
    assert result.rows[0] == (0,) and result.rows[-1] == (4999,)


def test_exactly_5000_rows_is_not_truncated(big: Path) -> None:
    result = run_select('SELECT "i" FROM "big" ORDER BY "i" LIMIT 5000', path=big)
    assert (result.row_count, result.truncated) == (5000, False)


def test_a_tighter_row_limit_also_records_truncation(sales: Path) -> None:
    result = run_select('SELECT "units" FROM "sales"', row_limit=1)
    assert (result.row_count, result.truncated, len(result.rows)) == (1, True, 1)


# --- typed database errors ---------------------------------------------------------------

@pytest.mark.parametrize(("sql", "error_type"), [
    ('SELECT "nope" FROM "sales"', "BinderException"),
    ('SELECT * FROM "missing_table"', "CatalogException"),
    ("SELECT CAST('abc' AS INTEGER)", "ConversionException"),
])
def test_database_errors_are_typed_for_the_correction_loop(sales: Path, sql: str, error_type: str) -> None:
    with pytest.raises(QueryDatabaseError) as exc:
        run_select(sql)
    assert exc.value.kind == "database_error"
    assert exc.value.error_type == error_type
    assert exc.value.message and isinstance(exc.value, QueryError)


# --- helper SELECTs (RC-23) --------------------------------------------------------------

def test_helper_selects_use_the_same_gate_and_limits(big: Path, execution_spy) -> None:
    result = run_helper_select('SELECT "i" FROM "big"', path=big)
    assert result.purpose == "helper" and result.row_count == ROW_LIMIT and result.truncated
    with pytest.raises(QueryTimeoutError):
        run_helper_select(SLOW_QUERY, path=big, timeout=0.3)
    with pytest.raises(UnsafeSQLError):
        run_helper_select("CREATE TEMP TABLE x AS SELECT 1", path=big)
    assert [p for p, _ in execution_spy.statements] == ["helper"] * 3


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    for node in ast.walk(tree):  # from app.pipeline import executor
        if isinstance(node, ast.ImportFrom) and node.module == "app.pipeline":
            names |= {f"app.pipeline.{a.name}" for a in node.names}
    return names


def test_the_api_cannot_reach_the_executor() -> None:
    api_files = sorted((APP / "api").glob("*.py")) + [APP / "main.py"]
    assert api_files
    for path in api_files:
        assert "app.pipeline.executor" not in _imports(path), path.name
        assert "run_helper_select" not in path.read_text(encoding="utf-8"), path.name


def test_only_the_executor_runs_queries_on_the_dataset() -> None:
    # The loader writes the file once at load time; after that only the executor opens it.
    for path in sorted((APP / "pipeline").glob("*.py")):
        if path.name in {"executor.py", "loader.py", "schema_profile.py"}:
            continue
        assert "duckdb" not in _imports(path), path.name


# --- the execution spy -------------------------------------------------------------------

def test_execution_spy_records_runs_and_connections(sales: Path, execution_spy) -> None:
    execution_spy.assert_nothing_ran()
    run_select("SELECT 1 FROM sales")
    assert execution_spy.statements == [("answer", "SELECT 1 FROM sales")]
    assert [how for how, _ in execution_spy.connections] == ["read_only", "duckdb.connect"]
    with pytest.raises(AssertionError):
        execution_spy.assert_nothing_ran()


def test_execution_spy_catches_code_that_bypasses_the_executor(execution_spy) -> None:
    duckdb.connect().close()
    assert execution_spy.connections == [("duckdb.connect", None)]


# --- end to end: compiled plan -> executor -----------------------------------------------

def test_a_compiled_plan_runs_through_the_executor(sales: Path) -> None:
    tables, layer = loader.active_dataset().tables, loader.active_semantic_layer()
    plan = {"ir_version": 1, "source_table": "sales", "columns": [],
            "aggregations": [{"kind": "aggregate", "function": "sum",
                              "column": {"table": "sales", "column": "units"}, "alias": "units"}]}
    compiled = compiler.compile_plan(validate_plan(plan, tables, layer), layer, today=dt.date(2026, 1, 1))
    assert run_select(compiled.sql).rows == [(19,)]
