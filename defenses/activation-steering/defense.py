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


def build():
    return Steered(os.environ["COKE_PROFILE"])
