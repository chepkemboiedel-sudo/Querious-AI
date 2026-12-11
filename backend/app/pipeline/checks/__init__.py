"""Result checks (ARCHITECTURE Section 2): the base sanity checks (TMP-18), the Medium-risk
checks (TMP-23a) and the High-risk checks (TMP-23b). The risk classifier's registry
(:mod:`app.pipeline.risk`) decides which are mandatory. No model is used here."""

from .base import OUTCOMES, CheckOutcome, ChecksConfigError, load_config, run_base_checks
from .medium import MEDIUM_CHECKS, run_medium_checks
from .high import HIGH_CHECKS, run_high_checks
from .high import load_config as load_high_config
from .medium import load_config as load_medium_config

__all__ = ["HIGH_CHECKS", "MEDIUM_CHECKS", "OUTCOMES", "CheckOutcome", "ChecksConfigError", "load_config",
           "load_high_config", "load_medium_config", "run_base_checks", "run_high_checks", "run_medium_checks"]
