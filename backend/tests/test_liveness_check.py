import logging

import pytest

import config
from liveness_check import check_liveness


@pytest.fixture(autouse=True)
def threshold(monkeypatch):
    monkeypatch.setattr(config, "LIVENESS_THRESHOLDS", {"model-a": -0.5, "model-b": 2.0})


def test_score_above_the_threshold_passes():
    result = check_liveness(1.0, "model-a")

    assert result.passed
    assert result.score == 1.0


def test_score_at_the_threshold_passes():
    assert check_liveness(-0.5, "model-a").passed


def test_score_below_the_threshold_fails():
    assert not check_liveness(-0.6, "model-a").passed


def test_no_score_fails():
    result = check_liveness(None, "model-a")

    assert not result.passed
    assert result.score is None


def test_each_model_is_judged_by_its_own_threshold():
    # The same score is live for one model and not for the other: scores
    # from different models aren't on the same scale.
    assert check_liveness(1.0, "model-a").passed
    assert not check_liveness(1.0, "model-b").passed


def test_a_model_with_no_threshold_fails_and_says_so(caplog):
    with caplog.at_level(logging.WARNING, logger="voiceguard.liveness"):
        result = check_liveness(99.0, "model-new")

    assert not result.passed
    assert result.score == 99.0
    assert "liveness_model_unknown model=model-new" in caplog.text


def test_every_model_the_service_can_run_has_a_threshold():
    assert {"aasist-first-try", "aasist-xlsr", "aasist-xlsr-tune"} <= set(config.liveness_thresholds(""))


def test_the_setting_replaces_only_the_models_it_names():
    thresholds = config.liveness_thresholds(" aasist-xlsr-tune = 1.3 , aasist-new=2 ")

    assert thresholds["aasist-xlsr-tune"] == 1.3
    assert thresholds["aasist-new"] == 2.0
    assert thresholds["aasist-xlsr"] == config.DEFAULT_LIVENESS_THRESHOLDS["aasist-xlsr"]
    # The defaults themselves are left alone.
    assert config.DEFAULT_LIVENESS_THRESHOLDS["aasist-xlsr-tune"] == 1.2


@pytest.mark.parametrize("setting", ["aasist-xlsr", "aasist-xlsr=high", "=1.2", "aasist-xlsr=nan"])
def test_a_malformed_setting_stops_the_server(setting):
    with pytest.raises(RuntimeError, match="LIVENESS_THRESHOLDS"):
        config.liveness_thresholds(setting)


def test_the_old_single_threshold_setting_stops_the_server():
    # It would apply to whichever model runs, which is what made the
    # rollout order matter.
    with pytest.raises(RuntimeError, match="remove it"):
        config.liveness_thresholds("", "1.7")
