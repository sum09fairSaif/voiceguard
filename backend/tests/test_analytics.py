"""Operational events for the dashboards (#278): PostHog only, allowlisted."""

import pytest

import analytics
import audit
import config
from audit import hashed


@pytest.fixture
def sent(monkeypatch):
    queued = []
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "phc_test")
    monkeypatch.setattr(audit, "_enqueue", lambda *args: queued.append(args))
    return queued


def test_an_event_goes_to_posthog_with_its_fields(sent):
    analytics.record("speech_to_text_call", "u1", outcome="ok", seconds=1.6, format="webm", purpose="verify")

    assert sent == [
        (
            "speech_to_text_call",
            hashed("u1"),
            None,
            {"outcome": "ok", "seconds": 1.6, "format": "webm", "purpose": "verify"},
        )
    ]


def test_without_a_user_it_is_anonymous(sent):
    analytics.record("api_started", version="abc1234")

    assert sent == [("api_started", None, None, {"version": "abc1234"})]


def test_fields_not_listed_for_the_event_are_dropped(sent):
    analytics.record("email_not_sent", purpose="reset_link", reason="ConnectError", email="sam@example.com", to="x")

    assert sent[0][3] == {"purpose": "reset_link", "reason": "ConnectError"}


def test_values_that_arent_plain_are_dropped(sent):
    analytics.record("health_warning", kind="switch_unreadable", name={"nested": "dict"})

    assert sent[0][3] == {"kind": "switch_unreadable"}


def test_an_unknown_event_is_only_logged(sent, caplog):
    analytics.record("made_up_event", outcome="ok")

    assert sent == []
    assert "analytics_not_recorded where=unknown_event event=made_up_event" in caplog.text


def test_nothing_is_sent_without_a_posthog_key(monkeypatch):
    queued = []
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "")
    monkeypatch.setattr(audit, "_enqueue", lambda *args: queued.append(args))

    analytics.record("api_started", version="abc1234")

    assert queued == []


def test_a_queue_problem_never_reaches_the_caller(monkeypatch, caplog):
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "phc_test")

    def broken(*args):
        raise RuntimeError("queue broke")

    monkeypatch.setattr(audit, "_enqueue", broken)

    analytics.record("api_started", version="abc1234")  # no exception

    assert "analytics_not_recorded where=posthog event=api_started reason=RuntimeError" in caplog.text


def test_operational_events_are_not_security_events():
    # They never reach audit_events or the Activity screen.
    assert not set(analytics.FIELDS) & audit.EVENTS


# --- Calls to outside services ----------------------------------------------


def test_a_model_service_call_is_timed_and_its_outcome_sent(sent):
    from embedding import Embedding, timed_embed

    result = Embedding(vector=[1.0], speech_seconds=1.0, clipped_share=0.0)

    assert timed_embed(lambda audio, name: result, b"x", "a.webm", "u1", "enroll") is result

    ((event, user, _reason, fields),) = sent
    assert (event, user, fields["outcome"], fields["purpose"]) == ("model_service_call", hashed("u1"), "ok", "enroll")
    assert fields["seconds"] >= 0


@pytest.mark.parametrize(
    ("error", "outcome"),
    [("unreadable", "unreadable"), ("unavailable", "unavailable"), ("other", "error")],
)
def test_a_failed_model_service_call_is_sent_and_still_raised(sent, error, outcome):
    from embedding import timed_embed
    from identity_check import IdentityUnavailable
    from transcription import AudioNotUnderstood

    exc = {"unreadable": AudioNotUnderstood("x"), "unavailable": IdentityUnavailable("x"), "other": RuntimeError("x")}[
        error
    ]

    def failing(audio, name):
        raise exc

    with pytest.raises(type(exc)):
        timed_embed(failing, b"x", "a.webm", "u1", "verify")

    assert sent[0][3]["outcome"] == outcome


@pytest.mark.parametrize(("purpose"), ["verify", "enroll"])
def test_a_speech_to_text_call_is_sent_without_the_words(sent, purpose):
    import logging

    from transcription import transcribe_and_log

    transcribe_and_log(
        lambda audio, name: "the secret passage", b"x", "attempt.webm", "u1", "a1", logging.getLogger("t"), purpose
    )

    ((event, user, _reason, fields),) = sent
    assert event == "speech_to_text_call" and user == hashed("u1")
    assert fields["outcome"] == "ok" and fields["format"] == "webm" and fields["purpose"] == purpose
    assert "the secret passage" not in str(sent)
