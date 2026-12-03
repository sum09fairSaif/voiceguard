"""One copy of a model for each device it runs on, never moved (#245).

A voice check runs on ZeroGPU's GPU when one is free and falls back to the
CPU when not (app.run_models), and the Space takes two checks at once. If
both used one model, moving it to whichever device a check needed, a check
on the CPU could pull the model off the GPU while another check was still
using it there, and that check would fail with a device error.

So each device gets its own copy: the CPU one loaded at startup, and the GPU
one made the first time a check runs on the GPU (ZeroGPU only allows the GPU
inside a @spaces.GPU call, so it can't be made at startup). After that each
copy stays where it is and is only read, so any number of checks can use
them at once.
"""

import threading
from collections.abc import Callable
from typing import Generic, TypeVar

Model = TypeVar("Model")


class PerDevice(Generic[Model]):
    """The model for each device: `cpu` for "cpu", and `make(device)` for any
    other, made once on first use."""

    def __init__(self, cpu: Model, make: Callable[[str], Model]):
        self._copies: dict[str, Model] = {"cpu": cpu}
        self._make = make
        # Only for making a copy, so two checks arriving together on a new
        # device don't both make one. Using a copy never waits.
        self._lock = threading.Lock()

    def get(self, device: str) -> Model:
        model = self._copies.get(device)
        if model is not None:
            return model
        with self._lock:
            model = self._copies.get(device)
            if model is None:
                # Stored only once it's complete, so another check never
                # gets half a copy. If making it fails, nothing is stored
                # and the next check tries again.
                model = self._make(device)
                self._copies[device] = model
        return model

    @property
    def cpu(self) -> Model:
        return self._copies["cpu"]
