import threading
import time

import pytest

from devices import PerDevice


class Model:
    def __init__(self, device):
        self.device = device


def test_the_cpu_model_is_the_one_loaded_at_startup():
    cpu = Model("cpu")
    models = PerDevice(cpu, Model)

    assert models.get("cpu") is cpu
    assert models.cpu is cpu


def test_another_device_gets_its_own_copy_made_once():
    made = []

    def make(device):
        made.append(device)
        return Model(device)

    models = PerDevice(Model("cpu"), make)
    gpu = models.get("cuda")

    assert gpu.device == "cuda"
    assert models.get("cuda") is gpu
    assert made == ["cuda"]
    # The CPU's model wasn't touched.
    assert models.cpu.device == "cpu"


def test_two_checks_arriving_together_on_a_new_device_make_one_copy():
    made = []
    start = threading.Barrier(4)

    def slow_make(device):
        made.append(device)
        time.sleep(0.05)
        return Model(device)

    models = PerDevice(Model("cpu"), slow_make)
    got = []

    def check():
        start.wait()
        got.append(models.get("cuda"))

    threads = [threading.Thread(target=check) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert made == ["cuda"]
    assert len(got) == 4 and all(model is got[0] for model in got)


def test_the_cpu_never_waits_for_a_copy_being_made():
    making = threading.Event()
    release = threading.Event()

    def slow_make(device):
        making.set()
        release.wait(5)
        return Model(device)

    models = PerDevice(Model("cpu"), slow_make)
    thread = threading.Thread(target=models.get, args=("cuda",))
    thread.start()
    making.wait(5)

    began = time.monotonic()
    assert models.get("cpu").device == "cpu"
    assert time.monotonic() - began < 0.5
    release.set()
    thread.join()


def test_a_copy_that_fails_to_be_made_is_tried_again():
    attempts = []

    def flaky_make(device):
        attempts.append(device)
        if len(attempts) == 1:
            raise RuntimeError("no GPU free")
        return Model(device)

    models = PerDevice(Model("cpu"), flaky_make)
    with pytest.raises(RuntimeError):
        models.get("cuda")

    assert models.get("cuda").device == "cuda"
    assert attempts == ["cuda", "cuda"]
