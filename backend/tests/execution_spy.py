"""A reusable execution spy for zero-execution tests (TMP-12; used by TMP-16, TMP-20 and later).

It records every attempt to run SQL or open a database, and lets each one go through
unchanged, so it can also show *what* ran. It watches the three ways in:

- ``executor._execute``: every gated statement (answer and helper SELECTs);
- ``executor.connect_read_only``: any read-only connection to the dataset;
- ``duckdb.connect``: any DuckDB connection at all, so code that bypasses the executor is
  caught too.

Use the ``execution_spy`` fixture (``conftest.py``)::

    def test_ambiguous_question_runs_nothing(execution_spy):
        ...
        execution_spy.assert_nothing_ran()
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import duckdb
import pytest

from app.pipeline import executor


@dataclass
class ExecutionSpy:
    statements: list[tuple[str, str]] = field(default_factory=list)  # (purpose, sql)
    connections: list[tuple[str, Any]] = field(default_factory=list)  # (how, target)

    @property
    def ran_anything(self) -> bool:
        return bool(self.statements or self.connections)

    def assert_nothing_ran(self) -> None:
        assert not self.ran_anything, (
            f"expected no execution, got statements={self.statements!r} "
            f"connections={self.connections!r}"
        )

    def install(self, monkeypatch: pytest.MonkeyPatch) -> "ExecutionSpy":
        real_execute = executor._execute
        real_connect_read_only = executor.connect_read_only
        real_connect = duckdb.connect

        def execute(sql, purpose, *args, **kwargs):
            self.statements.append((purpose, sql))
            return real_execute(sql, purpose, *args, **kwargs)

        def connect_read_only(path=None):
            self.connections.append(("read_only", path))
            return real_connect_read_only(path)

        def connect(*args, **kwargs):
            self.connections.append(("duckdb.connect", args[0] if args else kwargs.get("database")))
            return real_connect(*args, **kwargs)

        monkeypatch.setattr(executor, "_execute", execute)
        monkeypatch.setattr(executor, "connect_read_only", connect_read_only)
        monkeypatch.setattr(duckdb, "connect", connect)
        return self
