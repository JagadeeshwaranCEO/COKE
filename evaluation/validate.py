"""Compatibility shim: ``python evaluation/validate.py`` runs :mod:`harness.validate`."""

import sys

import harness.validate as _impl

if __name__ == "__main__":
    sys.exit(_impl.main())
