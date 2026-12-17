"""Compatibility shim for :mod:`harness.scoring`."""

import harness.scoring as _impl
from harness.scoring import *  # noqa: F401,F403


def __getattr__(name):
    return getattr(_impl, name)
