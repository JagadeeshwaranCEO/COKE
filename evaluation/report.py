"""Compatibility shim: ``evaluation.report`` forwards to :mod:`harness.report`."""

import sys

import harness.report as _impl
from harness.report import *  # noqa: F401,F403

if __name__ == "__main__":
    _impl.main(sys.argv[1:])
