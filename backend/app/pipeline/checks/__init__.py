"""Result checks (ARCHITECTURE Section 2): the base sanity checks (TMP-18) and, later, the
risk-specific check registry (TMP-22, TMP-23a, TMP-23b). No model is used here."""

from .base import OUTCOMES, CheckOutcome, ChecksConfigError, load_config, run_base_checks

__all__ = ["OUTCOMES", "CheckOutcome", "ChecksConfigError", "load_config", "run_base_checks"]
