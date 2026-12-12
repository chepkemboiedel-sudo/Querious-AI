"""The deterministic trust policy: verification support (TMP-24, Issue #34; RC-17, US-05, DD-08; H6, H11).

:func:`assess` is a pure function. It maps the signals recorded for one attempt to a
verification-support level, ``high``, ``medium``, ``low`` or ``not_available``, with
plain-language reasons from fixed templates. No model is involved, and no percentage or
score is produced (H11, POLICY terminology).

The RC-17 policy (``trust-policy-v1``), as decided by the owner on #34:

- **Not available** blocks the answer. It applies when the meaning is unresolved, the plan did
  not pass validation, compile or run, a mandatory check failed, is unavailable or was not run,
  or the provenance is incomplete.
- **Low** applies when every mandatory check passed but a non-blocking warning remains: any check
  outcome of ``warning`` (an empty result included) or a truncated result. Low overrides Medium.
- **Medium** applies when every mandatory check passed after at least one corrected attempt.
- **High** applies when the meaning was clear or chosen by the user, every stage and mandatory
  check passed, the provenance is complete, no correction was needed and no warning remains.

Every set of reasons ends with the note that verification support is not a probability that
the answer is correct (RISK-04, screen 7).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Literal

__all__ = ["NOT_A_PROBABILITY", "TRUST_POLICY_VERSION", "CheckSignal", "TrustAssessment", "TrustLevel",
           "TrustSignals", "assess"]

TRUST_POLICY_VERSION = "trust-policy-v1"
TrustLevel = Literal["high", "medium", "low", "not_available"]
Interpretation = Literal["clear", "chosen", "unresolved"]

#: The note every set of reasons ends with (RISK-04, screen 7; owner's change on #34).
NOT_A_PROBABILITY = "Verification support is not a probability that the answer is correct."

_LABEL = {"high": "High", "medium": "Medium", "low": "Low", "not_available": "Not available"}

# The checks the pipeline itself enforces before a result exists. They are mandatory for every
# class (RC-18) and pass when their stage succeeded.
STAGE_CHECKS = ("schema_validation", "read_only_safety", "execution_limits")


@dataclass(frozen=True)
class CheckSignal:
    """One recorded check: its outcome, whether it is mandatory, and its detail (names only)."""

    check: str
    outcome: Literal["passed", "failed", "warning", "unavailable", "not_run"]
    mandatory: bool
    detail: str | None = None


@dataclass(frozen=True)
class TrustSignals:
    """The recorded signals for one attempt. Nothing here comes from a model's own judgement."""

    interpretation: Interpretation
    validated: bool
    compiled: bool
    executed: bool
    attempt: int
    checks: tuple[CheckSignal, ...] = ()
    truncated: bool = False
    provenance_complete: bool = False
    provenance_missing: tuple[str, ...] = ()

    def for_audit(self) -> dict:
        data = asdict(self)
        data["checks"] = [asdict(c) for c in self.checks]
        data["provenance_missing"] = list(self.provenance_missing)
        return data


@dataclass(frozen=True)
class TrustAssessment:
    level: TrustLevel
    reasons: tuple[str, ...]
    blocked_by: tuple[str, ...] = field(default_factory=tuple)
    policy_version: str = TRUST_POLICY_VERSION

    @property
    def label(self) -> str:
        return _LABEL[self.level]

    @property
    def released(self) -> bool:
        return self.level != "not_available"


def _names(checks: Sequence[CheckSignal]) -> str:
    return ", ".join(c.check for c in checks)


def assess(signals: TrustSignals) -> TrustAssessment:
    """Map recorded signals to verification support (RC-17). Pure: same signals, same result."""
    reasons: list[str] = []
    blocked: list[str] = []
    mandatory = [c for c in signals.checks if c.mandatory]

    if signals.interpretation == "unresolved":
        blocked.append("interpretation")
        reasons.append("The question has more than one meaning and none was chosen.")
    if not (signals.validated and signals.compiled and signals.executed):
        blocked.append("stages")
        reasons.append("The plan did not pass validation, compile and run.")
    failed = [c for c in mandatory if c.outcome == "failed"]
    if failed:
        blocked.append("failed_checks")
        reasons.append(f"A required check did not pass: {_names(failed)}.")
    unavailable = [c for c in mandatory if c.outcome in ("unavailable", "not_run")]
    if unavailable:
        blocked.append("unavailable_checks")
        reasons.append(f"A required check could not run: {_names(unavailable)}.")
    if not signals.provenance_complete:
        blocked.append("provenance")
        missing = ", ".join(signals.provenance_missing) or "not recorded"
        reasons.append(f"Which data the answer used could not be fully recorded ({missing}).")

    if blocked:
        return TrustAssessment("not_available",
                               ("Verification support: Not available, so no answer is shown.", *reasons,
                                NOT_A_PROBABILITY), tuple(blocked))

    reasons.append("Your question had one clear meaning." if signals.interpretation == "clear"
                   else "You chose the meaning of your question.")
    reasons.append("The plan passed validation, and the query compiled and ran within its limits.")
    reasons.append("Every required check passed.")
    reasons.append("Which data the answer used is recorded.")

    warnings = [c for c in signals.checks if c.outcome == "warning"]
    corrected = signals.attempt > 1
    if warnings or signals.truncated:
        level: TrustLevel = "low"
        for check in warnings:
            reasons.append(f"A check left a warning ({check.check}): {check.detail}" if check.detail
                           else f"A check left a warning ({check.check}).")
        if signals.truncated:
            reasons.append("The table shows only part of the result, because it reached the row limit.")
        if corrected:
            reasons.append("The plan was corrected before this answer, but the warning sets the level.")
    elif corrected:
        level = "medium"
        reasons.append("The plan was corrected before this answer.")
    else:
        level = "high"
        reasons.append("No correction was needed, and no warning remains.")
    return TrustAssessment(level, (f"Verification support: {_LABEL[level]}.", *reasons, NOT_A_PROBABILITY))
