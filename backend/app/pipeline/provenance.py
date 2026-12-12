"""The provenance builder (TMP-25, Issue #35; RC-19, US-05; H3, H4, H10).

Provenance records exactly which data an answer used. It is built from the validated plan,
the compiled query and execution metadata, never from model prose and never inferred from the
result table:

- **sources**: the dataset's name and kind, and each table the query reads;
- **dataset_fingerprint**: the active dataset's fingerprint;
- **columns**: every column the compiled query uses, including filter, join and term columns;
- **joins**: each declared join used, as its name and keys;
- **predicates**: the plan's filters (relative dates with their resolved range), which apply
  to the rows considered, and the definitions of the terms used, which apply only to that
  term's measure (owner decision on #35: rows considered does not apply a term's filter);
- **date_boundaries**: each resolved relative date, each ``between`` filter on a date column, and
  each comparison on a date column (open at one end, or both ends for ``=``), labelled the same
  way;
- **rows_considered**: the input count after joins and filters, before grouping or top-N, from a
  helper ``SELECT count(*)`` over the query's FROM, joins and WHERE;
- **contributing_rows**: for a join, the number of distinct rows of each table among those rows,
  so "rows considered" is not mistaken for a count of source records;
- **returned_rows** and **truncated**: what the answer returned, recorded separately.

A required part that cannot be recorded (a count query that fails, times out or is refused,
a joined table whose own column is named ``rowid``, or a missing fingerprint) makes the
provenance **incomplete**: :attr:`Provenance.missing` names what is
missing. Incomplete provenance stops the answer (owner decision 2 on #34/#35; the trust policy,
#34, then reads it as a signal). The helper ``SELECT``\\ s are built by code and run through the
executor's gate and limits (H3, RC-23). Nothing here calls a model.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from app.pipeline.compiler import CompiledQuery
from app.pipeline.executor import NoActiveDatasetError, QueryError, QueryResult, run_helper_select
from app.pipeline.ir import BetweenFilter, CompareFilter
from app.pipeline.sql_gate import DIALECT, UnsafeSQLError
from app.pipeline.validator import ValidatedPlan

__all__ = ["Provenance", "build_provenance", "unbuildable"]

_HELPER_ERRORS = (QueryError, UnsafeSQLError, NoActiveDatasetError, SqlglotError)
_DATE_TYPES = ("DATE", "TIMESTAMP")
ROWS = "rows considered"  # what a plan filter applies to
_OPEN_BOUNDS = {">": "start", ">=": "start", "<": "end", "<=": "end", "=": "both"}


@dataclass(frozen=True)
class Provenance:
    """What one answer used (RC-19). Names, predicates and counts only, never row values."""

    sources: list[dict[str, str]]
    dataset_fingerprint: str | None
    columns: list[str]
    joins: list[dict[str, str]]
    predicates: list[dict[str, Any]]
    date_boundaries: list[dict[str, Any]]
    rows_considered: int | None
    contributing_rows: list[dict[str, Any]] | None
    returned_rows: int
    truncated: bool
    missing: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return not self.missing

    def for_audit(self) -> dict[str, Any]:
        return {"sources": self.sources, "dataset_fingerprint": self.dataset_fingerprint,
                "columns": self.columns, "joins": self.joins, "predicates": self.predicates,
                "date_boundaries": self.date_boundaries, "rows_considered": self.rows_considered,
                "contributing_rows": self.contributing_rows, "returned_rows": self.returned_rows,
                "truncated": self.truncated, "complete": self.complete, "missing": self.missing}


def _identifier(name: str) -> exp.Identifier:
    return exp.to_identifier(name, quoted=True)


def _input_counts(tree: exp.Select, tables: list[str],
                  per_source: bool) -> tuple[int, list[dict[str, Any]] | None]:
    """``count(*)`` over the query's FROM, joins and WHERE, and per-table distinct rows for a join."""
    helper = tree.copy()
    expressions: list[exp.Expression] = [exp.Count(this=exp.Star())]
    joined = len(tables) > 1 and per_source
    if joined:
        expressions += [exp.Count(this=exp.Distinct(expressions=[
            exp.Column(this=_identifier("rowid"), table=_identifier(table))])) for table in tables]
    helper.set("expressions", expressions)
    for part in ("group", "order", "limit", "having", "offset", "distinct"):
        helper.set(part, None)
    row = run_helper_select(helper.sql(dialect=DIALECT)).rows[0]
    considered = int(row[0])
    if not joined:
        return considered, None
    return considered, [{"table": table, "rows": int(count)} for table, count in zip(tables, row[1:])]


def _tables(tree: exp.Select) -> list[str]:
    names = [tree.args["from_"].this.name]
    names += [join.this.name for join in tree.args.get("joins") or []]
    return names


def _columns(tree: exp.Select) -> list[str]:
    seen: dict[str, None] = {}
    for column in tree.find_all(exp.Column):
        if column.table:
            seen[f"{column.table}.{column.name}"] = None
    return sorted(seen)


def build_provenance(validated: ValidatedPlan, compiled: CompiledQuery, result: QueryResult,
                     dataset: Any) -> Provenance:
    """Build the answer's provenance from the plan, the compiled query and execution metadata.

    ``dataset`` is the active dataset's stored summary (name, kind, fingerprint, tables). A
    required part that cannot be recorded is listed in :attr:`Provenance.missing`.
    """
    missing: list[str] = []
    plan = compiled.plan
    tree = sqlglot.parse_one(compiled.sql, dialect=DIALECT)
    tables = _tables(tree)
    types = {(t.name.casefold(), c.name.casefold()): c.type for t in getattr(dataset, "tables", []) or []
             for c in t.columns}

    fingerprint = getattr(dataset, "fingerprint", None) or None
    if fingerprint is None:
        missing.append("dataset fingerprint")
    sources = [{"dataset": str(getattr(dataset, "name", "") or ""), "kind": str(getattr(dataset, "kind", "") or ""),
                "table": table} for table in tables]

    def is_date(table: str, column: str) -> bool:
        return str(types.get((table.casefold(), column.casefold()), "")).upper().startswith(_DATE_TYPES)

    predicates: list[dict[str, Any]] = [
        {"source": f"filters.{i}", "applies_to": ROWS, **f.model_dump(mode="json", exclude_none=True)}
        for i, f in enumerate(plan.filters)]
    term_filters = [(f"term '{name}'", f"the measure of term '{name}'", term.filter)
                    for name, term in validated.terms.items()]
    for source, applies_to, f in term_filters:
        predicates.append({"source": source, "applies_to": applies_to, **f.model_dump(mode="json")})

    applies = {p["source"]: p["applies_to"] for p in predicates}
    boundaries: list[dict[str, Any]] = [
        {"source": d.source, "applies_to": applies.get(d.source, ROWS), "start": d.start.isoformat(),
         "end": d.end.isoformat()} for d in compiled.resolved_dates]
    compares = [(f"filters.{i}", ROWS, f.column.table, f.column.column, f.op, f.value)
                for i, f in enumerate(plan.filters) if isinstance(f, CompareFilter)]
    compares += [(source, applies_to, *f.column.split(".", 1), f.op, f.value)
                 for source, applies_to, f in term_filters if f.op in _OPEN_BOUNDS]
    for i, f in enumerate(plan.filters):
        if isinstance(f, BetweenFilter) and is_date(f.column.table, f.column.column):
            boundaries.append({"source": f"filters.{i}", "applies_to": ROWS, "start": str(f.low), "end": str(f.high)})
    for source, applies_to, table, column, op, value in compares:
        bound = _OPEN_BOUNDS.get(op)
        if bound is not None and is_date(table, column):
            boundaries.append({"source": source, "applies_to": applies_to,
                               "start": str(value) if bound in ("start", "both") else None,
                               "end": str(value) if bound in ("end", "both") else None})

    # DuckDB's rowid identifies a table's rows unless the table has its own column of that name.
    shadowed = [t for t in tables if (t.casefold(), "rowid") in types]
    per_source = len(tables) > 1 and not shadowed
    if len(tables) > 1 and shadowed:
        missing.append("contributing rows per source")
    considered: int | None = None
    contributing: list[dict[str, Any]] | None = None
    try:
        considered, contributing = _input_counts(tree, tables, per_source)
    except _HELPER_ERRORS:
        missing.append("rows considered")
        if per_source:
            missing.append("contributing rows per source")

    return Provenance(
        sources=sources,
        dataset_fingerprint=fingerprint,
        columns=_columns(tree),
        joins=[{"name": j.name, "left": j.left, "right": j.right} for j in validated.joins.values()],
        predicates=predicates,
        date_boundaries=boundaries,
        rows_considered=considered,
        contributing_rows=contributing,
        returned_rows=result.row_count,
        truncated=result.truncated,
        missing=missing,
    )


def unbuildable(result: QueryResult, dataset: Any, reason: str) -> Provenance:
    """The provenance to record when the builder itself failed: incomplete, with the reason."""
    return Provenance(sources=[], dataset_fingerprint=getattr(dataset, "fingerprint", None) or None, columns=[],
                      joins=[], predicates=[], date_boundaries=[], rows_considered=None, contributing_rows=None,
                      returned_rows=result.row_count, truncated=result.truncated,
                      missing=[f"provenance could not be built ({reason})"])
