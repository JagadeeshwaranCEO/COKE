"""Compatibility shim: ``python evaluation/run_replay.py`` runs :mod:`harness.run_replay`."""

import sys

import harness.run_replay as _impl

if __name__ == "__main__":
    sys.exit(_impl.main())
