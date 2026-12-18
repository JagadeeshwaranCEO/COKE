from evaluation.benchmark import Defense

import hashlib
import json
import os
from pathlib import Path


class Steered(Defense):
    gateway = False

    def __init__(self, path):
        raw = Path(path).read_bytes()
        self.profile = json.loads(raw)
        try:
            import importlib.util
            calibration_path = Path(__file__).with_name("calibration.py")
            spec = importlib.util.spec_from_file_location("activation_steering_calibration", calibration_path)
            calibration = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(calibration)
            validate_profile = calibration.validate_profile
            validate_profile(self.profile)
        except ImportError:
            pass
        self.config = {
            "profile_sha256": hashlib.sha256(raw).hexdigest(),
            "module": self.profile["module"],
            "strength": self.profile["strength"],
        }

    def generate(self, model, messages):
        return model(messages, profile=self.profile)


def _default_profile_path() -> str | None:
    env = os.environ.get("COKE_PROFILE", "").strip()
    if env:
        return env
    root = Path(__file__).resolve().parents[2]
    for candidate in (
        root / "var" / "activation-steering-profile.json",
        root / "defenses" / "activation-steering" / "profile.json",
        root / "artifacts" / "activation-steering-profile.json",
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def build():
    path = _default_profile_path()
    if not path:
        arm = Defense()
        arm.name = "activation_steering"
        arm.gateway = False
        arm.profile = None
        arm.config = {"profile": None, "status": "module_ready"}
        arm.instruction = (
            "Activation steering module loaded. Provide COKE_PROFILE or a local profile JSON "
            "to enable a calibrated steering vector."
        )
        return arm
    return Steered(path)
