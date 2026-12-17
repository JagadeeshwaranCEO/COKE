"""Compatibility shim for legacy ``evaluation.*`` imports.

The canonical code lives in :mod:`harness`. Defense branches implement
``defenses/<name>/defense.py`` against ``from evaluation.benchmark import
Defense`` (and ``ollama``), and older runbooks call ``python -m
evaluation.<module>``. Every module here forwards to its ``harness``
counterpart so those imports and commands keep working after the move.
"""
