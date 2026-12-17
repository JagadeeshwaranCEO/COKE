import pytest
from evaluation.benchmark import load_arm


def test_component(tmp_path, monkeypatch):
    assert load_arm("gateway").gateway
