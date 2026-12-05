"""The single safety gate: exactly one read-only ``SELECT``, or nothing runs (RC-01, RC-23; H3, AR-2).

The compiler (TMP-11) checks its own output with :func:`check_read_only_select`, and the
safe executor (TMP-12) checks every statement with it again, right before execution, for
the main answer query and for internal helper ``SELECT``s alike. There is no other gate.

Refused, before anything runs:

- empty input, text SQLGlot cannot parse, and more than one statement;
- any statement that is not a ``SELECT``: DML, DDL (``TEMP`` tables, views and macros
  included: owner decision 2A on #4), ``COPY``, ``ATTACH``, ``PRAGMA``, ``SET`` ...;
- a ``SELECT`` that contains a write, DDL or ``SELECT ... INTO``;
- a ``SELECT`` that reads anything but the dataset's own tables: table functions in
  ``FROM`` (``read_csv``, ``range``, ``query`` ...), file-reading or SQL-running functions
  anywhere (``read_text``, ``glob``, ``getenv`` ...), and a table name that is qualified
  with a schema or catalog or looks like a file path.

The read-only connection (external access off, configuration locked) still stands behind
this gate; the gate is the first line, not the only one.
"""

from __future__ import annotations

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

DIALECT = "duckdb"


class UnsafeSQLError(ValueError):
    """The SQL is not exactly one read-only ``SELECT``, so it was not run (H3)."""


_WRITE_OR_DDL: tuple[type[exp.Expression], ...] = (
    exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create, exp.Drop, exp.Alter,
    exp.Into, exp.Copy, exp.Command, exp.Pragma, exp.Set, exp.Use, exp.Transaction,
    exp.Commit, exp.Rollback, exp.TruncateTable, exp.Attach, exp.Detach, exp.LoadData,
)

# Functions that read files or the environment, or run SQL text, wherever they appear.
_FILE_OR_SQL_FUNCTIONS = frozenset({
    "glob", "query", "query_table", "getenv", "sniff_csv", "parquet_scan",
    "parquet_metadata", "parquet_schema", "parquet_file_metadata", "parquet_kv_metadata",
    "iceberg_scan", "delta_scan", "json_execute_serialized_sql", "current_setting",
    "duckdb_secrets",
})
_FILE_READING_NODES: tuple[type[exp.Expression], ...] = (exp.ReadCSV, exp.ReadParquet)
_PATH_CHARACTERS = (".", "/", "\\", ":")


def _function_name(node: exp.Func) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.this).lower()
    return node.sql_name().lower()


def check_read_only_select(sql: str) -> None:
    """Raise :class:`UnsafeSQLError` unless ``sql`` is exactly one read-only ``SELECT``."""
    try:
        statements = [s for s in sqlglot.parse(sql, read=DIALECT) if s is not None]
    except SqlglotError:
        raise UnsafeSQLError("The SQL could not be parsed, so it is not run.") from None
    if len(statements) != 1:
        raise UnsafeSQLError(f"Exactly one statement may run; found {len(statements)}.")
    statement = statements[0]
    if not isinstance(statement, exp.Select):
        raise UnsafeSQLError(
            f"Only a read-only SELECT may run; this is a {statement.key.upper()} statement."
        )
    for node in statement.walk():
        if isinstance(node, _WRITE_OR_DDL):
            raise UnsafeSQLError(f"Only a read-only SELECT may run; it contains {node.key.upper()}.")
        if isinstance(node, _FILE_READING_NODES):
            raise UnsafeSQLError("Only the dataset's own tables may be read; it reads a file.")
        if isinstance(node, exp.Func):
            name = _function_name(node)
            if name.startswith("read_") or name in _FILE_OR_SQL_FUNCTIONS:
                raise UnsafeSQLError(
                    f"Only the dataset's own tables may be read; it calls {name.upper()}."
                )
        if isinstance(node, exp.Table):
            _check_table(node)


def _check_table(table: exp.Table) -> None:
    if not isinstance(table.this, exp.Identifier):
        raise UnsafeSQLError("Only the dataset's own tables may be read; it uses a table function.")
    if table.args.get("db") is not None or table.args.get("catalog") is not None:
        raise UnsafeSQLError("Only the dataset's own tables may be read; table names are not qualified.")
    if any(c in table.name for c in _PATH_CHARACTERS):
        raise UnsafeSQLError("Only the dataset's own tables may be read; the table name looks like a file.")
