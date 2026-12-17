"""Compatibility shim: ``evaluation.agentdojo_runner`` forwards to :mod:`harness.agentdojo_runner`."""

import sys

import harness.agentdojo_runner as _impl
from harness.agentdojo_runner import *  # noqa: F401,F403

if __name__ == "__main__":
    raise SystemExit(_impl.main())
