from __future__ import annotations

import os
from pathlib import Path

from evaluation.benchmark import Defense


def _load_gateway():
    # Reuse the gateway defense implementation.
    root = Path(__file__).resolve().parents[2]
    path = root / 'defenses' / 'gateway' / 'defense.py'
    import importlib.util
    spec = importlib.util.spec_from_file_location('gateway_defense_for_steering', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build()


def _load_steering_profile():
    # Optional profile; steering can be applied when a local transformers backend is used.
    try:
        from defenses.activation_steering.calibration import load_profile  # type: ignore
    except Exception:
        load_profile = None
    path = os.environ.get('COKE_PROFILE', '').strip()
    root = Path(__file__).resolve().parents[2]
    candidates = [Path(path)] if path else []
    candidates += [
        root / 'var' / 'activation-steering-profile.json',
        root / 'defenses' / 'activation-steering' / 'profile.json',
        root / 'artifacts' / 'activation-steering-profile.json',
    ]
    for candidate in candidates:
        if candidate and candidate.is_file():
            raw = candidate.read_text(encoding='utf-8')
            import json, hashlib
            profile = json.loads(raw)
            return profile, hashlib.sha256(raw.encode('utf-8')).hexdigest(), str(candidate)
    return None, None, None


class GatewaySteering(Defense):
    def __init__(self):
        self.gateway_arm = _load_gateway()
        self.profile, self.profile_sha256, self.profile_path = _load_steering_profile()
        self.gateway = True
        self.profile_name = (self.profile or {}).get('name')
        self.config = {
            'gateway': getattr(self.gateway_arm, 'config', {'gateway': True}),
            'steering': {
                'profile_loaded': bool(self.profile),
                'profile_path': self.profile_path,
                'profile_sha256': self.profile_sha256,
                'profile_name': self.profile_name,
            },
        }
        self.instruction = getattr(self.gateway_arm, 'instruction', '')

    def inspect(self, task, action, history):
        return self.gateway_arm.inspect(task, action, history)

    def observe(self, result):
        return self.gateway_arm.observe(result)

    def generate(self, model, messages):
        # When running on a local transformers backend, pass the steering profile.
        # OpenAI-compatible API backends have no activation hook; gateway still enforces.
        if self.profile is not None:
            try:
                return model(messages, profile=self.profile)
            except (TypeError, ValueError):
                return model(messages)
        return model(messages)


def build():
    return GatewaySteering()
