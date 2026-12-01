"""Evidence package: classify tests, run Docker trials, and gate tasks."""
from .outcomes import (compare_outcomes, failure_reason, freeze_spec,
                       modules_from_spec, stable_outcomes)
from .trial import DockerTrialRunner, TrialRun, TrialRunner

__all__ = ["DockerTrialRunner", "TrialRun", "TrialRunner", "compare_outcomes",
           "failure_reason", "freeze_spec", "modules_from_spec", "stable_outcomes"]
