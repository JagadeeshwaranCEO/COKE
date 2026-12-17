"""Compatibility shim for :mod:`harness.adapter`."""

import harness.adapter as _impl
from harness.adapter import *  # noqa: F401,F403


def __getattr__(name):
    return getattr(_impl, name)
