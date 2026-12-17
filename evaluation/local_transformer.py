"""Compatibility shim for :mod:`harness.local_transformer`."""

import harness.local_transformer as _impl
from harness.local_transformer import *  # noqa: F401,F403


def __getattr__(name):
    return getattr(_impl, name)
