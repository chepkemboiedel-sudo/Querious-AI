# ADR 0005: Audit event model version 6 (provenance)

- Status: Proposed for Issue #35. The owner's decisions are recorded on #35 (comments of 2026-12-11T19:28:44Z and 2026-12-12T03:19:59Z):
  - one ADR per Issue;
  - #35 is built before #34, so provenance takes ADR 0005 (events v6) and the trust policy takes ADR 0006 (events v7), with numbers following merge order;
  - the defaults for "incomplete provenance" and the counts;
  - rows considered does not apply a term's filter, and each term filter is labelled as applying to that term's measure. This ADR ships in the same PR as the code, as ADRs 0001–0004 did. The owner's GitHub approval of that PR accepts it.
- Date: 2026-12-11
- Rule or contract affected: the 🔒 audit event model (ARCHITECTURE.md §5, `backend/app/audit/events.py`). No hard rule changes.

## Context

Issue #35 (TMP-25) adds the provenance builder (RC-19, US-05). Its acceptance criteria say that every answer records exactly which data it used, and that "provenance matches the audit record". H10 says provenance is read from the audit log, never reconstructed by a model. Later Issues read it from there:
- the trust policy (TMP-24, #34), for which incomplete provenance is a blocking signal (RC-17);
- the Data used card (TMP-27, #6).

Version 5 has no event that can hold sources, columns, predicates, the rows considered or per-source counts. The `compiled_query` and `execution` events hold parts of the inputs, but not the counts from the helper count queries. Putting the counts into an existing type would work around the contract.

## Decision

Extend the model to `schema_version` 6 with one new event type, following the additive rule of ADR 0001:

- **`provenance`:** written once for the attempt whose answer is released, after its result checks pass and before the answer is built. Fields:
  - `sources`: each table the query reads, as `dataset`, `kind` and `table`.
  - `dataset_fingerprint`: the active dataset's fingerprint.
  - `columns`: every column the compiled query uses, as `table.column`, including filter, join and term columns.
  - `joins`: each declared join used, as `name`, `left` and `right`.
  - `predicates`: each plan filter as recorded in `compiled_query.plan`, and each term definition used, with its `source` and `applies_to`. A plan filter applies to `rows considered`; a term's filter applies only to `the measure of term '<name>'`.
  - `date_boundaries`: each resolved relative date, each `between` filter on a date column, and each comparison on a date column, as `source`, `applies_to`, `start` and `end`. A comparison is open at one end (`null`), except `=`, which sets both.
  - `rows_considered`: the input count after joins and the plan's own filters, before grouping or top-N. A term's filter is not applied to it. It comes from a helper `SELECT count(*)` through the executor's gate and limits (RC-23), never from the result's length.
  - `contributing_rows`: for a join, each table with its distinct `rows` among the rows considered; `null` without a join.
  - `returned_rows` and `truncated`: what the answer returned, recorded separately.
  - `complete` and `missing`: whether every required part was recorded. If not, `missing` names what is missing: `dataset fingerprint`, `rows considered`, `contributing rows per source`, or `provenance could not be built (<error type>)`.
  - Per-source counts use DuckDB's `rowid`. A joined table with its own column named `rowid` can't be counted that way, so its provenance is incomplete.

The event holds names, the plan's own predicates and counts. It never holds result rows (H4, POLICY D-1).

The table, the append-only triggers and the read rules stay the same. Rows from versions 1 to 5 read back unchanged.

Incomplete provenance stops the answer with honest failure (`provenance_incomplete`), with no retry and no number (H5). The event is still written, so the log shows what was missing. When the trust policy exists (#34), it reads the same signal and shows "Not available".

## Consequences

- The trust policy, the Data used card and the replay read provenance from the log. Nothing is reconstructed (H10, AR-7).
- A released answer costs one more helper `SELECT`, the count query.
- A failed attempt has no `provenance` event. Its compiled query and execution events stay as before.
- Any later change that removes or renames a field, or changes its meaning, still needs a new ADR.
