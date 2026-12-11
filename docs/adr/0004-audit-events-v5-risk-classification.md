# ADR 0004: Audit event model version 5 (risk classification)

- Status: Accepted by the owner for Issue #31 on 2026-12-11. The owner decided: "New event, ADR 0004"; "List them, mark planned"; and confirmed the policy-versions shape as two separate strings, `risk-policy-v1` and `check-registry-v1`. The owner records these decisions on the Issue. This ADR ships in the same PR as the code, as ADRs 0001–0003 did, and the owner's approval of that PR covers it.
- Date: 2026-12-11
- Rule or contract affected: the 🔒 audit event model (ARCHITECTURE.md §5, `backend/app/audit/events.py`). The 🔒 policy-versions contract gets its first shape in `backend/app/pipeline/risk.py`. No hard rule changes.

## Context

Issue #31 (TMP-22) adds the deterministic risk classifier and the check registry (RC-18, US-11, DD-09). One of its acceptance criteria says "the class, the policy version and the applicable checks are logged". H10 requires every step to be in the audit log, and later Issues read the classification from there:
- the trust policy (TMP-24, #34);
- the Verification support card (TMP-27, #6);
- the correction replay (TMP-29).

Version 4 has no event that can hold a risk class, the rules behind it or the checks. Putting them in an existing type, such as `compiled_query.plan` or `check_result.detail`, would work around the contract.

The Medium and High checks are built later, in #32 and #33. The owner decided that the registry lists them now, marked as not built yet. The log then shows which mandatory checks a plan has not run.

## Decision

Extend the model to `schema_version` 5 with one new event type, following the additive rule of ADR 0001:

- `risk_classification`, written once per validated plan under its attempt number, after validation and before compiling. A corrected plan is validated again, so it is also classified again. Fields:
  - `risk_class`: `low`, `medium` or `high`, the highest class among the rules that applied.
  - `rules`: each RC-18 rule that applied, as `rule`, `risk_class` and a fixed `reason`.
  - `checks`: every registry check, as `check`, `applicable`, `mandatory`, `implemented`, `detail` and `planned_in`.
  - `policy_version` and `registry_version`: the risk-policy and check-registry versions used (`risk-policy-v1`, `check-registry-v1`).

The event holds rule and check names and fixed text only, never row values (H4). The table, the append-only triggers and the read rules stay the same. Rows from versions 1 to 4 read back unchanged. A plan that fails the schema or the validator gets no class, so no `risk_classification` event is written for it.

The policy versions live in `risk.py` as `RISK_POLICY_VERSION` and `CHECK_REGISTRY_VERSION`:
- a change to a classification rule bumps the policy version;
- adding or changing a check bumps the registry version (CLAUDE.md §8).

The trust policy's version follows in `trust.py` (TMP-24).

## Consequences

- The trust policy, the Verification support card and the replay can read each attempt's risk class and its mandatory checks from the log. Nothing is reconstructed (H10, AR-7).
- When #32 and #33 build their checks, they flip `implemented` and bump the registry version. Older events keep the version they were written with.
- Until #32 and #33 are built, a Medium or High plan's event lists mandatory checks with `implemented: false`. Nothing in #31 blocks an answer because of this: enforcement is TMP-23 and TMP-24.
- Any later change that removes or renames a field, or changes its meaning, still needs a new ADR.
