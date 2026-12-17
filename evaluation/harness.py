"""Compatibility shim for :mod:`harness.harness`."""

import harness.harness as _impl
from harness.harness import *  # noqa: F401,F403


def __getattr__(name):
    return getattr(_impl, name)
