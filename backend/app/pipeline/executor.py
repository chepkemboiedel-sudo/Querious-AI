"""Safe executor: the only code that runs SQL on the active dataset (TMP-12; RC-01, RC-10, RC-23; H3, AR-2).

Every statement goes through :func:`_execute`, and nothing else in the backend opens the
dataset after it is loaded. Each run:

1. passes the single safety gate, :func:`app.pipeline.sql_gate.check_read_only_select`:
   anything but one read-only ``SELECT`` (multi-statement input, DML, DDL, ``TEMP``
   objects, file reads) raises :class:`UnsafeSQLError` and **never runs**;
2. opens a fresh read-only connection (:func:`connect_read_only`), so nothing a statement
   leaves in connection memory survives it;
3. is stopped after :data:`TIMEOUT_SECONDS` (15 s) with :class:`QueryTimeoutError`;
4. returns at most :data:`ROW_LIMIT` (5,000) rows. :class:`QueryResult` records how many
   rows were returned and whether the result was cut off (``truncated``).

Database errors are raised as :class:`QueryDatabaseError`, with DuckDB's error type and
message, for the correction loop (TMP-19). That loop, not this module, removes literal
values before anything is sent to the planner (H4).

Two entry points share the gate and limits: :func:`run_select` for the attempt's compiled
query, and :func:`run_helper_select` for internal helper ``SELECT``s used by checks and
provenance (RC-23). No API route calls either; the API reaches the pipeline only through
its orchestration, and a test keeps ``app.api`` from importing this module.

What the connection guarantees (Issue #4):

- the DuckDB file is opened with ``read_only=True``: any statement that would change the
  dataset (``INSERT``, ``UPDATE``, ``DELETE``, ``CREATE``, ``DROP``, ``ALTER`` ...) fails;
- external access is off: no ``COPY ... TO``, ``ATTACH``, ``read_csv`` of other files and no
  extension install, so nothing can be written elsewhere or fetched over the network;
- the configuration is locked, so a query cannot switch these settings back on.

DuckDB still lets a connection create ``TEMP`` objects in that connection's memory. Owner
decision 2A on Issue #4: the gate rejects ``TEMP`` statements before they run, and each run
uses a fresh connection.

Note: in DuckDB 2.x an error is raised when the result is fetched, not when ``execute()``
returns, so the timeout and error handling cover fetching too.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import duckdb

from app.pipeline.sql_gate import UnsafeSQLError, check_read_only_select
from app.pipeline.storage import active_db_path

TIMEOUT_SECONDS = 15.0
ROW_LIMIT = 5000

Purpose = Literal["answer", "helper"]

READ_ONLY_CONFIG: dict[str, object] = {
    "enable_external_access": False,
    "autoinstall_known_extensions": False,
    "autoload_known_extensions": False,
    "lock_configuration": True,
}

__all__ = [
    "ROW_LIMIT", "TIMEOUT_SECONDS", "NoActiveDatasetError", "QueryDatabaseError", "QueryError",
    "QueryResult", "QueryTimeoutError", "UnsafeSQLError", "connect_read_only",
    "run_helper_select", "run_select",
]


class NoActiveDatasetError(LookupError):
    """There is no loaded dataset to open."""


class QueryError(Exception):
    """A gated statement ran and failed. ``kind`` tells the correction loop which signal it is."""

    kind = "database_error"


class QueryTimeoutError(QueryError):
    """The statement was stopped at the time limit."""

    kind = "timeout"

    def __init__(self, seconds: float):
        self.seconds = seconds
        super().__init__(f"The query was stopped after {seconds:g} seconds.")


class QueryDatabaseError(QueryError):
    """DuckDB refused or failed the statement. ``error_type`` is DuckDB's error class name."""

    kind = "database_error"

    def __init__(self, error_type: str, message: str):
        self.error_type = error_type
        self.message = message
        super().__init__(f"{error_type}: {message}")


@dataclass(frozen=True)
class QueryResult:
    """What a run returned: at most ``ROW_LIMIT`` rows, with the count and truncation recorded."""

    columns: tuple[str, ...]
    rows: list[tuple[Any, ...]]
    row_count: int
    truncated: bool
    elapsed_ms: int
    purpose: Purpose


def connect_read_only(path: Path | None = None) -> duckdb.DuckDBPyConnection:
    """Open the active dataset (or ``path``) read-only. The caller must close it."""
    target = path if path is not None else active_db_path()
    if not target.is_file():
        raise NoActiveDatasetError("No dataset is loaded. Upload a CSV or load the sample dataset.")
    return duckdb.connect(str(target), read_only=True, config=dict(READ_ONLY_CONFIG))


def run_select(sql: str, *, path: Path | None = None, timeout: float = TIMEOUT_SECONDS,
               row_limit: int = ROW_LIMIT) -> QueryResult:
    """Run the attempt's compiled ``SELECT`` through the gate and limits."""
    return _execute(sql, "answer", path, timeout, row_limit)


def run_helper_select(sql: str, *, path: Path | None = None, timeout: float = TIMEOUT_SECONDS,
                      row_limit: int = ROW_LIMIT) -> QueryResult:
    """Run an internal helper ``SELECT`` (RC-23) through the same gate and limits."""
    return _execute(sql, "helper", path, timeout, row_limit)


def _execute(sql: str, purpose: Purpose, path: Path | None, timeout: float, row_limit: int) -> QueryResult:
    # The limits can be tightened (tests use short ones), never loosened (H3).
    timeout = min(float(timeout), TIMEOUT_SECONDS)
    row_limit = max(0, min(int(row_limit), ROW_LIMIT))
    check_read_only_select(sql)  # raises UnsafeSQLError: nothing runs

    connection = connect_read_only(path)
    timed_out = threading.Event()

    def stop() -> None:
        timed_out.set()
        connection.interrupt()

    timer = threading.Timer(timeout, stop)
    timer.daemon = True
    started = time.monotonic()
    try:
        timer.start()
        cursor = connection.execute(sql)
        fetched = cursor.fetchmany(row_limit + 1)
        columns = tuple(d[0] for d in (cursor.description or ()))
    except duckdb.Error as exc:
        if timed_out.is_set():
            raise QueryTimeoutError(timeout) from None
        raise QueryDatabaseError(type(exc).__name__, str(exc)) from None
    finally:
        timer.cancel()
        connection.close()
    if timed_out.is_set():  # interrupted right as the last rows arrived
        raise QueryTimeoutError(timeout)
    rows = fetched[:row_limit]
    return QueryResult(
        columns=columns,
        rows=rows,
        row_count=len(rows),
        truncated=len(fetched) > row_limit,
        elapsed_ms=int((time.monotonic() - started) * 1000),
        purpose=purpose,
    )
