"""Result checks (ARCHITECTURE Section 2): the base sanity checks (TMP-18), the Medium-risk
checks (TMP-23a) and, later, the High-risk checks (TMP-23b). The risk classifier's registry
(:mod:`app.pipeline.risk`) decides which are mandatory. No model is used here."""

from .base import OUTCOMES, CheckOutcome, ChecksConfigError, load_config, run_base_checks
from .medium import MEDIUM_CHECKS, run_medium_checks
from .medium import load_config as load_medium_config

__all__ = ["MEDIUM_CHECKS", "OUTCOMES", "CheckOutcome", "ChecksConfigError", "load_config",
           "load_medium_config", "run_base_checks", "run_medium_checks"]
