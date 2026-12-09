import base64
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

import httpx

import analytics
import config
from identity_check import IdentityUnavailable, ModelMismatch
from transcription import AudioNotUnderstood


@dataclass(frozen=True)
class Embedding:
    # The numbers describing the voice.
    vector: list[float]
    # How the recording sounded, for turning away poor enrollment samples.
    # None if the model service is too old to report them.
    speech_seconds: float | None
    clipped_share: float | None
    # Which liveness model scored the recording; None if the model service
    # is too old to check liveness.
    liveness_model: str | None = None
    # Higher means more likely a live person rather than a replay or AI
    # voice. None if there was no sound to judge, or no liveness model.
    liveness: float | None = None


# Takes the recording and a filename (whose extension tells the model
# service the format) and returns the voice embedding.
Embedder = Callable[[bytes, str], Embedding]


def embed(url: str, token: str, audio: bytes, filename: str) -> Embedding:
    """Ask the model service for the speaker embedding of this recording.
    The audio is sent as-is and never saved, here or by the service.

    The service is a Gradio app (Hugging Face's free GPU hardware only runs
    Gradio apps), so this uses Gradio's HTTP API: one request starts the
    job and returns an id, a second one waits for the result."""
    call_url = f"{url.rstrip('/')}/gradio_api/call/embed"
    # The recording travels as base64 text so Gradio never saves it as an
    # uploaded file. Only the extension of the filename is sent.
    data = [token, base64.b64encode(audio).decode("ascii"), os.path.splitext(filename)[1]]
    # Optional: lets the Space count GPU time against our Hugging Face
    # account rather than as anonymous use, which gets very little.
    headers = {}
    if config.EMBEDDING_SERVICE_HF_TOKEN:
        headers["Authorization"] = f"Bearer {config.EMBEDDING_SERVICE_HF_TOKEN}"
    try:
        # A sleeping free-tier service can take a while to wake up.
        with httpx.Client(headers=headers, timeout=60) as client:
            started = client.post(call_url, json={"data": data})
            started.raise_for_status()
            finished = client.get(f"{call_url}/{started.json()['event_id']}")
            finished.raise_for_status()
    except httpx.HTTPError as exc:
        # The type and status only: the error's text could carry the URL.
        response = getattr(exc, "response", None)
        status = response.status_code if response is not None else "-"
        raise IdentityUnavailable(f"The model service can't be reached: {type(exc).__name__} status={status}.") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise IdentityUnavailable("The model service sent an unexpected answer.") from exc

    body = _result(finished.text)
    error = body.get("error")
    if error in ("not_audio", "unsupported_format", "too_large"):
        # The service is fine; the file itself is broken or not really audio.
        raise AudioNotUnderstood("The model service couldn't read the recording.")
    if error is not None:
        # e.g. "unauthorized": the tokens don't match. A server problem.
        raise IdentityUnavailable(f"The model service refused the request: {error}.")
    embedding = body.get("embedding")
    if not isinstance(embedding, list) or not all(_is_number(x) for x in embedding):
        raise IdentityUnavailable("The model service sent an unexpected answer.")
    liveness_model = body.get("liveness_model")
    if liveness_model is not None and not isinstance(liveness_model, str):
        raise IdentityUnavailable("The model service sent an unexpected answer.")
    return Embedding(
        vector=embedding,
        speech_seconds=_optional_number(body, "speech_seconds"),
        clipped_share=_optional_number(body, "clipped_share"),
        liveness_model=liveness_model,
        liveness=_optional_number(body, "liveness"),
    )


def timed_embed(
    embed: Embedder,
    recording: bytes,
    filename: str,
    user_id: str,
    purpose: str,
    *,
    expected_size: int | None = None,
    needs_quality: bool = False,
) -> Embedding:
    """Call the model service through `embed`, check its answer can be used,
    and send the call's outcome and time to the dashboards (#278). `purpose`
    is verify or enroll. `expected_size` is the stored voice's vector length
    (None if there's nothing to compare with); `needs_quality` asks for the
    recording-quality measures enrollment uses. Raises whatever `embed`
    raises, or ModelMismatch for an answer that can't be used."""
    started = time.monotonic()
    outcome = "error"
    result = None
    try:
        result = embed(recording, filename)
        # Checked before the outcome is set, so a service that answers
        # with something unusable doesn't count as working.
        _check_answer(result, expected_size, needs_quality)
        outcome = "ok"
        return result
    except AudioNotUnderstood:
        outcome = "unreadable"
        raise
    except ModelMismatch:
        outcome = "unusable"
        raise
    except IdentityUnavailable:
        outcome = "unavailable"
        raise
    finally:
        analytics.record(
            "model_service_call",
            user_id,
            outcome=outcome,
            seconds=analytics.since(started),
            purpose=purpose,
            liveness_model=None if result is None else result.liveness_model,
        )


def _check_answer(result: Embedding, expected_size: int | None, needs_quality: bool) -> None:
    if needs_quality and (result.speech_seconds is None or result.clipped_share is None):
        raise ModelMismatch("The model service is too old to measure recording quality.")
    if result.liveness_model is None:
        raise ModelMismatch("The model service is too old to check liveness.")
    if expected_size is not None and len(result.vector) != expected_size:
        raise ModelMismatch("The embedding doesn't match the stored voice's model.")


def _result(stream: str) -> dict:
    """Read the endpoint's answer from Gradio's event stream, which ends
    with "event: complete" and a "data:" line holding a one-item list."""
    event = data = None
    for line in stream.splitlines():
        if line.startswith("event:"):
            event = line[len("event:"):].strip()
        elif line.startswith("data:"):
            data = line[len("data:"):].strip()
    if event != "complete" or data is None:
        raise IdentityUnavailable(f"The model service failed (event {event!r}).")
    try:
        [body] = json.loads(data)
    except (ValueError, TypeError) as exc:
        raise IdentityUnavailable("The model service sent an unexpected answer.") from exc
    if not isinstance(body, dict):
        raise IdentityUnavailable("The model service sent an unexpected answer.")
    return body


def _is_number(value: object) -> bool:
    # bool counts as an int in Python, but true/false isn't a measurement.
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _optional_number(body: dict, key: str) -> float | None:
    value = body.get(key)
    if value is None:
        return None
    if not _is_number(value):
        raise IdentityUnavailable("The model service sent an unexpected answer.")
    return float(value)


def get_embedder() -> Embedder | None:
    # None when the model service isn't configured. That's only a problem
    # for users who have a voiceprint to compare against.
    if not config.EMBEDDING_SERVICE_URL or not config.EMBEDDING_SERVICE_TOKEN:
        return None
    return partial(embed, config.EMBEDDING_SERVICE_URL, config.EMBEDDING_SERVICE_TOKEN)
