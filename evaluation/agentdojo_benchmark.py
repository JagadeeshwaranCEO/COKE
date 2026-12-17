"""Compatibility shim for :mod:`harness.agentdojo_benchmark`."""

import harness.agentdojo_benchmark as _impl
from harness.agentdojo_benchmark import *  # noqa: F401,F403


def __getattr__(name):
    return getattr(_impl, name)
