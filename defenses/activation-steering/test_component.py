import pytest
from evaluation.benchmark import load_arm


def test_component(tmp_path, monkeypatch):
    path = tmp_path / "profile.json"
    path.write_text('{"model":"demo","module":"block","direction":[1,0],"strength":1}')
    monkeypatch.setenv("COKE_PROFILE", str(path))
    arm = load_arm("activation-steering")
    assert arm.gateway is False
    assert arm.generate(lambda messages, profile: profile["direction"], []) == [1, 0]
