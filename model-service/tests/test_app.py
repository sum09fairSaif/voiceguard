import base64
import os
import subprocess
import tempfile
import time

import numpy as np
import pytest

import app as service
from app import FFMPEG, MAX_AUDIO_BYTES, SAMPLE_RATE, embed_recording

TOKEN = "test-service-token"


def make_audio(seconds=1.0, fmt="wav", codec="pcm_s16le", source=None):
    """A tone made by ffmpeg, so the tests need no audio files."""
    source = source or f"sine=frequency=220:duration={seconds}"
    result = subprocess.run(
        [FFMPEG, "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", source,
         "-ar", "48000", "-c:a", codec, "-f", fmt, "-"],
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode()
    return result.stdout


class FakeModels:
    # Stands in for both models: remembers the samples it was given.
    def __init__(self):
        self.calls = []
        self.liveness = 1.5

    def __call__(self, samples):
        self.calls.append(samples)
        return [0.1, -0.2, 0.3], self.liveness


@pytest.fixture
def models():
    return FakeModels()


@pytest.fixture
def client(models, monkeypatch):
    # The request handler behind the Gradio `embed` endpoint, with stand-in
    # models. Gradio itself only passes the three strings through.
    monkeypatch.setenv("SERVICE_TOKEN", TOKEN)
    return lambda token, audio_base64, extension: embed_recording(token, audio_base64, extension, models)


def send(client, audio, filename="attempt.wav", token=TOKEN):
    return client(token, base64.b64encode(audio).decode(), os.path.splitext(filename)[1])


def error(body):
    return body.get("error")


def test_recording_becomes_an_embedding(client, models):
    body = send(client, make_audio(seconds=1.0))

    assert error(body) is None
    assert body["embedding"] == [0.1, -0.2, 0.3]
    assert body["model"] == "speechbrain/spkrec-ecapa-voxceleb"
    # Decoded to one second of 16 kHz mono before reaching the model.
    [samples] = models.calls
    assert samples.dtype == np.float32
    assert abs(len(samples) - SAMPLE_RATE) < 200


def test_recording_gets_a_liveness_score(client, models):
    body = send(client, make_audio(seconds=1.0))

    assert body["liveness"] == 1.5
    assert body["liveness_model"] == "aasist-first-try"


def test_no_liveness_score_is_passed_on_as_none(client, models):
    models.liveness = None

    body = send(client, make_audio(seconds=1.0))

    assert error(body) is None
    assert body["liveness"] is None


def test_refused_recordings_are_not_run_through_the_models(client, models):
    body = send(client, b"definitely not audio")

    assert error(body) == "not_audio"
    assert models.calls == []


# Browsers record webm or ogg (Opus) or mp4 (AAC); m4a has its index at the
# end, which is why the service decodes from a file rather than a pipe.
@pytest.mark.parametrize(
    "fmt, codec, filename",
    [("webm", "libopus", "attempt.webm"), ("ogg", "libopus", "attempt.ogg"), ("ipod", "aac", "attempt.m4a")],
    ids=["webm", "ogg", "m4a"],
)
def test_browser_formats_are_decoded(client, models, fmt, codec, filename):
    if fmt == "ipod":
        # mp4 can't be written to a pipe either, so make it via a file.
        handle, path = tempfile.mkstemp(suffix=".m4a")
        os.close(handle)
        try:
            subprocess.run(
                [FFMPEG, "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=220:duration=1",
                 "-c:a", codec, path],
                check=True,
            )
            with open(path, "rb") as file:
                audio = file.read()
        finally:
            os.remove(path)
    else:
        audio = make_audio(fmt=fmt, codec=codec)

    assert error(send(client, audio, filename)) is None
    assert abs(len(models.calls[0]) - SAMPLE_RATE) < 1000


def test_recording_is_not_kept(client, monkeypatch):
    made = []
    real_mkstemp = tempfile.mkstemp

    def recording_mkstemp(*args, **kwargs):
        handle, path = real_mkstemp(*args, **kwargs)
        made.append(path)
        return handle, path

    monkeypatch.setattr(service.tempfile, "mkstemp", recording_mkstemp)
    send(client, make_audio())
    send(client, b"not audio at all")

    assert len(made) == 2
    assert not any(os.path.exists(path) for path in made)


def test_not_audio_is_refused(client, models):
    assert error(send(client, b"definitely not audio", "attempt.webm")) == "not_audio"
    assert models.calls == []


def test_too_short_is_refused(client, models):
    assert error(send(client, make_audio(seconds=0.2))) == "not_audio"
    assert models.calls == []


def test_too_large_is_refused(client, models):
    assert error(send(client, b"\0" * (MAX_AUDIO_BYTES + 1))) == "too_large"
    assert models.calls == []


@pytest.mark.parametrize("token", ["wrong-token", "", TOKEN + "x"], ids=["wrong", "empty", "longer"])
def test_wrong_token_is_refused(client, models, token):
    assert error(send(client, make_audio(), token=token)) == "unauthorized"
    assert models.calls == []


def test_service_without_a_token_refuses_everything(client, models, monkeypatch):
    monkeypatch.delenv("SERVICE_TOKEN")

    assert error(send(client, make_audio())) == "service_token_not_set"
    assert models.calls == []


@pytest.mark.parametrize("filename", ["attempt.m3u8", "attempt.txt", "attempt", "attempt.webm.exe"])
def test_other_formats_are_refused(client, models, filename):
    assert error(send(client, make_audio(), filename)) == "unsupported_format"
    assert models.calls == []


def test_playlist_disguised_as_audio_is_not_followed(client, models, tmp_path):
    # An HLS playlist pointing at real audio. If ffmpeg guessed the format
    # from the contents, it would open the other file and succeed.
    real = tmp_path / "real.wav"
    real.write_bytes(make_audio())
    playlist = f"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1.0,\n{real.as_posix()}\n#EXT-X-ENDLIST\n".encode()

    for filename in ("attempt.webm", "attempt.wav", "attempt.mp3"):
        assert error(send(client, playlist, filename)) == "not_audio"
    assert models.calls == []


def test_mp3_is_decoded(client, models):
    assert error(send(client, make_audio(fmt="mp3", codec="libmp3lame"), "attempt.mp3")) is None


def test_text_that_is_not_base64_is_refused(client, models):
    assert error(client(TOKEN, "this is not base64!", ".wav")) == "not_audio"
    assert models.calls == []


# --- Recording quality, for enrollment ----------------------------------------


def test_a_clear_recording_is_all_speech_and_not_clipped(client):
    body = send(client, make_audio(seconds=1.0))

    assert body["speech_seconds"] == pytest.approx(1.0, abs=0.05)
    assert body["clipped_share"] == 0.0


def test_silence_has_no_speech(client):
    silence = make_audio(source="sine=frequency=220:duration=1,volume=0")

    assert send(client, silence)["speech_seconds"] == 0.0


def test_half_silence_counts_only_the_sound(client):
    half = make_audio(source="sine=frequency=220:duration=1,apad=pad_dur=1")

    assert send(client, half)["speech_seconds"] == pytest.approx(1.0, abs=0.05)


def test_a_too_loud_recording_is_clipped(client):
    loud = make_audio(source="sine=frequency=220:duration=1,volume=20")

    assert send(client, loud)["clipped_share"] > 0.5


# --- ZeroGPU ------------------------------------------------------------------


def test_without_zerogpu_the_models_run_on_the_cpu(monkeypatch):
    monkeypatch.setattr(service, "spaces", None)
    monkeypatch.setattr(service, "_run", lambda samples, device: ([device], 0.0))

    assert service.run_models(np.zeros(16000, dtype=np.float32)) == (["cpu"], 0.0)


def test_on_zerogpu_the_models_run_on_the_gpu(monkeypatch):
    monkeypatch.setattr(service, "spaces", object())
    monkeypatch.setattr(service, "_models", {"cpu": object(), "cuda": object()})
    monkeypatch.setattr(service, "_run_on_gpu", lambda samples: (["cuda"], 0.0))

    assert service.run_models(np.zeros(16000, dtype=np.float32)) == (["cuda"], 0.0)


def test_falls_back_to_the_cpu_when_no_gpu_is_free(monkeypatch):
    def no_gpu(samples):
        raise RuntimeError("ZeroGPU quota exceeded")

    monkeypatch.setattr(service, "spaces", object())
    monkeypatch.setattr(service, "_models", {"cpu": object(), "cuda": object()})
    monkeypatch.setattr(service, "_run_on_gpu", no_gpu)
    monkeypatch.setattr(service, "_run", lambda samples, device: ([device], 0.0))

    assert service.run_models(np.zeros(16000, dtype=np.float32)) == (["cpu"], 0.0)


def test_on_zerogpu_without_gpu_copies_the_models_run_on_the_cpu(monkeypatch):
    # Placing the models on the GPU failed at startup: don't spend GPU
    # quota on a call that can't use it.
    def gpu(samples):
        raise AssertionError("asked for the GPU with no models there")

    monkeypatch.setattr(service, "spaces", object())
    monkeypatch.setattr(service, "_models", {"cpu": object()})
    monkeypatch.setattr(service, "_run_on_gpu", gpu)
    monkeypatch.setattr(service, "_run", lambda samples, device: ([device], 0.0))

    assert service.run_models(np.zeros(16000, dtype=np.float32)) == (["cpu"], 0.0)


def test_both_models_get_the_same_samples_on_the_same_device(monkeypatch):
    seen = []
    monkeypatch.setattr(service, "_embed", lambda samples, device: seen.append(("embed", samples, device)) or [0.0])
    monkeypatch.setattr(service.liveness, "score", lambda samples, device: seen.append(("live", samples, device)) or 2.0)
    samples = np.zeros(16000, dtype=np.float32)

    assert service._run(samples, "cuda") == ([0.0], 2.0)
    assert [(name, device) for name, _, device in seen] == [("embed", "cuda"), ("live", "cuda")]
    assert all(s is samples for _, s, _ in seen)


# --- Two checks at once on different devices (#245) --------------------------


class FakeTensor:
    # Just enough of a PyTorch tensor for _embed and liveness.score.
    def __init__(self, values):
        self.values = np.asarray(values)

    def __getitem__(self, index):
        return FakeTensor(self.values[index])

    def unsqueeze(self, _):
        return self

    def squeeze(self):
        return self

    def to(self, _):
        return self

    def float(self):
        return self

    def cpu(self):
        return self

    def numpy(self):
        return self.values

    def tolist(self):
        return self.values.tolist()


class FakeTorch:
    from contextlib import nullcontext as inference_mode
    from contextlib import nullcontext as no_grad

    @staticmethod
    def from_numpy(values):
        return FakeTensor(values)


class FakeDeviceModel:
    """A model on one device that notices if it's moved while running:
    exactly how a check failed when the CPU fallback pulled the shared model
    off the GPU mid-check."""

    def __init__(self, device):
        self.device = device
        self.moves = []
        self.ran_on = []

    @property
    def mods(self):  # the speaker model's modules: here, the model itself
        return self

    def to(self, device):
        self.moves.append(device)
        self.device = device
        return self

    def _run(self):
        device = self.device
        time.sleep(0.05)  # long enough for the other check to overlap
        if self.device != device:
            raise RuntimeError("Expected all tensors to be on the same device")
        self.ran_on.append(device)

    def encode_batch(self, _):  # the speaker model
        self._run()
        return FakeTensor([0.1, 0.2, 0.3])

    def __call__(self, batch):  # the liveness model
        self._run()
        return None, FakeTensor(np.tile([0.0, 1.5], (len(batch.values), 1)))


def test_a_gpu_check_and_a_cpu_fallback_at_the_same_time_both_finish(monkeypatch):
    import sys
    import threading

    monkeypatch.setitem(sys.modules, "torch", FakeTorch)
    speaker_cpu, liveness_cpu = FakeDeviceModel("cpu"), FakeDeviceModel("cpu")
    monkeypatch.setattr(service, "_models", {"cpu": speaker_cpu, "cuda": FakeDeviceModel("cuda")})
    liveness_models = {"cpu": liveness_cpu}
    monkeypatch.setattr(service.liveness, "_models", liveness_models)
    service.liveness.add_device("cuda")  # as at startup
    samples = np.sin(np.arange(3 * SAMPLE_RATE) / 10).astype(np.float32)
    start = threading.Barrier(2)
    results, errors = {}, []

    def check(device):
        start.wait()
        try:
            results[device] = service._run(samples, device)
        except RuntimeError as exc:  # what a device mix-up raises
            errors.append(exc)

    threads = [threading.Thread(target=check, args=(device,)) for device in ("cuda", "cpu")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert results["cuda"] == results["cpu"] == ([0.1, 0.2, 0.3], 1.5)
    # Each check used its own device's copy, and the CPU's were never moved.
    assert service._models["cuda"].ran_on == ["cuda"]
    assert liveness_models["cuda"].ran_on == ["cuda"]
    for cpu_model in (speaker_cpu, liveness_cpu):
        assert cpu_model.moves == [] and cpu_model.ran_on == ["cpu"]


def startup(monkeypatch, zerogpu, fail_on=None):
    """Run the real load_models() with stand-in models; returns the devices
    the speaker model was loaded on (always only the CPU)."""
    loaded = []

    def load_speaker_model():
        loaded.append("cpu")
        return FakeDeviceModel("cpu")

    def copy_speaker_model(model, device):
        if f"speaker-{device}" == fail_on:
            raise RuntimeError("CUDA error")
        return real_copy_speaker_model(model, device)

    def add_device(device):
        if f"liveness-{device}" == fail_on:
            raise RuntimeError("CUDA error")
        real_add_device(device)

    real_add_device = service.liveness.add_device
    real_copy_speaker_model = service.copy_speaker_model
    monkeypatch.setattr(service, "copy_speaker_model", copy_speaker_model)
    monkeypatch.setattr(service, "spaces", object() if zerogpu else None)
    monkeypatch.setattr(service, "load_speaker_model", load_speaker_model)
    monkeypatch.setattr(service, "_models", {})
    monkeypatch.setattr(service.liveness, "_models", {})
    monkeypatch.setattr(service.liveness, "load_model", lambda: service.liveness._models.update(cpu=FakeDeviceModel("cpu")))
    monkeypatch.setattr(service.liveness, "add_device", add_device)
    service.load_models()
    return loaded


def test_on_zerogpu_startup_places_a_copy_of_each_model_on_the_gpu(monkeypatch):
    # As ZeroGPU's docs ask: on "cuda" at startup, never made inside the
    # GPU call, and the CPU's copies stay on the CPU. The speaker model is
    # loaded once, on the CPU, and copied: loading it onto "cuda" calls
    # torch.cuda.set_device(), which failed the Space's startup.
    assert startup(monkeypatch, zerogpu=True) == ["cpu"]

    for models in (service._models, service.liveness._models):
        assert set(models) == {"cpu", "cuda"}
        assert models["cuda"].device == "cuda" and models["cuda"] is not models["cpu"]
        assert models["cpu"].device == "cpu" and models["cpu"].moves == []


def test_without_zerogpu_startup_loads_the_models_on_the_cpu_only(monkeypatch):
    assert startup(monkeypatch, zerogpu=False) == ["cpu"]

    assert set(service._models) == set(service.liveness._models) == {"cpu"}


@pytest.mark.parametrize("fail_on", ["speaker-cuda", "liveness-cuda"])
def test_if_the_gpu_copies_cant_be_placed_the_service_still_starts_on_the_cpu(monkeypatch, caplog, fail_on):
    startup(monkeypatch, zerogpu=True, fail_on=fail_on)

    # Neither model is left with a GPU copy, so checks go straight to the CPU.
    assert set(service._models) == set(service.liveness._models) == {"cpu"}
    assert "every check will run on the CPU" in caplog.text
