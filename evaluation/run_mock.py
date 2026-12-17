"""Compatibility shim: ``python -m evaluation.run_mock`` runs :mod:`harness.run_mock`."""

import sys

import harness.run_mock as _impl
from harness.run_mock import *  # noqa: F401,F403

if __name__ == "__main__":
    sys.exit(_impl.main())
