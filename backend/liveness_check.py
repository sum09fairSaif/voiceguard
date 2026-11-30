import logging
from dataclasses import dataclass

import config

logger = logging.getLogger("voiceguard.liveness")


@dataclass(frozen=True)
class LivenessResult:
    # The model service's liveness score: higher means more likely a live
    # person rather than a replay or AI voice. Not a probability. None if
    # the recording had no sound to judge.
    score: float | None
    passed: bool


def check_liveness(score: float | None, model: str) -> LivenessResult:
    """Is this recording a live person, by the threshold for the model that
    scored it? Nothing to judge counts as a fail, and so does a model with no
    threshold: a check that can't run must not let an attempt through."""
    threshold = config.LIVENESS_THRESHOLDS.get(model)
    if threshold is None:
        logger.warning("liveness_model_unknown model=%s: add its threshold to LIVENESS_THRESHOLDS", model)
        return LivenessResult(score=score, passed=False)
    return LivenessResult(score=score, passed=score is not None and score >= threshold)
