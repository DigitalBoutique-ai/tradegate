from __future__ import annotations

from datetime import timedelta

import pytest

from tradegate.core.gate import Gate
from tests.helpers import T0


class FakeClock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, seconds: int):
        self.t += timedelta(seconds=seconds)


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def gate(tmp_path, clock):
    return Gate(tmp_path / "state", clock)


@pytest.fixture
def store(gate):
    return gate.store
