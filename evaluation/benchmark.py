"""Compatibility shim: ``evaluation.benchmark`` forwards to :mod:`harness.benchmark`."""

import harness.benchmark as _impl
from harness.benchmark import *  # noqa: F401,F403
from harness.benchmark import __all__  # noqa: F401

if __name__ == "__main__":
    _impl.main()
