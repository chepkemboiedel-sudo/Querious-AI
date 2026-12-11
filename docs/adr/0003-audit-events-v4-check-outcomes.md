# ADR 0003: Audit event model version 4 (check outcomes)

- Status: Accepted by the owner on Issue #28 (OD-5 decision of 2026-12-10, item 6, option A). The PR waits for the owner's approval before merge.
- Date: 2026-12-10
- Rule or contract affected: the 🔒 audit event model (ARCHITECTURE.md §5, `backend/app/audit/events.py`). No hard rule changes.

## Context

Issue #28 (TMP-18) adds the base result checks. Its acceptance criteria require that each check records exactly one outcome, `passed`, `failed`, `warning` or `unavailable`, and that the outcomes are written to the audit log (H10). The owner also decided (OD-5, item 5) that the check configuration's version is recorded with every outcome. Version 3's `check_result` has only `passed: bool` and `detail`, which cannot hold four outcomes. Encoding the outcome in `detail` would work around the contract.

## Decision

Extend the model to `schema_version` 4 with two fields that have defaults on the existing `check_result` type (the ADR 0001 additive rule):

- `outcome`: `passed`, `failed`, `warning` or `unavailable` (default `null`, so older rows read back unchanged);
- `config_version`: the version of the check configuration that produced the outcome (default `null`).

`passed` keeps its meaning for older readers: it is true for `passed` and `warning`, false for `failed` and `unavailable`. The table, the append-only triggers and the read rules stay the same.

## Consequences

- The trust policy (TMP-24) and the correction loop (TMP-19) can read a check's exact outcome from the log, and tell an unavailable check from a failed one.
- Changes to the thresholds can be traced: every outcome names the configuration version it used.
- Rows written by versions 1 to 3 read back with `outcome` and `config_version` at `null`.
- Any later change that removes or renames a field, or changes its meaning, still needs a new ADR.
