"""Compatibility shim for :mod:`harness.agentdojo_suite`."""

import harness.agentdojo_suite as _impl
from harness.agentdojo_suite import *  # noqa: F401,F403


def __getattr__(name):
    return getattr(_impl, name)
