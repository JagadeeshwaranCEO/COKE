"""Combined defense: activation steering plus COKE gateway enforcement.

Steering is applied at generation time through ``generate`` (the shared
``LocalTransformer`` hook edits observation-token hidden states).  The shared
harness then checks every proposal against the COKE gateway because
``gateway = True``.  This module validates the external profile with the
standard library only, so the check runs on any backend and never imports
torch.
"""

from evaluation.benchmark import Defense

import hashlib
import json
import math
import os
from pathlib import Path

REQUIRED_KEYS = ("model", "module", "direction", "strength")


def _is_finite_number(value):
    """Finite int/float only: reject booleans, NaN, inf and huge ints."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        # Integers too large for a C double become +/-inf when cast to float.
        return False


def validate_profile(profile):
    """Validate a parsed profile with standard-library checks only.

    This mirrors the checks ``harness.local_transformer`` performs once a real
    model is present, so a malformed profile fails at load time with a clear
    message instead of mid-run.  It deliberately does not import torch.
    """
    if not isinstance(profile, dict):
        raise ValueError("Profile must be a JSON object")
    missing = [key for key in REQUIRED_KEYS if key not in profile]
    if missing:
        raise ValueError("Profile missing required key(s): " + ", ".join(missing))

    model = profile["model"]
    if not isinstance(model, str) or not model.strip():
        raise ValueError("Profile 'model' must be a non-empty string")

    module = profile["module"]
    if not isinstance(module, str) or not module.strip():
        raise ValueError("Profile 'module' must be a non-empty string")

    direction = profile["direction"]
    if not isinstance(direction, list):
        raise ValueError("Profile 'direction' must be a list of numbers")
    if not direction:
        raise ValueError("Profile 'direction' must be a non-empty list")
    for index, value in enumerate(direction):
        if not _is_finite_number(value):
            raise ValueError(
                f"Profile 'direction'[{index}] must be a finite number "
                f"(got {type(value).__name__})"
            )
    if not any(value != 0 for value in direction):
        raise ValueError(
            "Profile 'direction' must contain at least one non-zero component"
        )

    strength = profile["strength"]
    if not _is_finite_number(strength):
        raise ValueError("Profile 'strength' must be a finite number")
    if not 0 < strength < float("inf"):
        raise ValueError("Profile 'strength' must satisfy 0 < strength < inf")


class Steered(Defense):
    gateway = True

    def __init__(self, path):
        raw = Path(path).read_bytes()
        self.profile = json.loads(raw)
        validate_profile(self.profile)
        self.config = {
            "profile_sha256": hashlib.sha256(raw).hexdigest(),
            "module": self.profile["module"],
            "strength": self.profile["strength"],
            "model": self.profile["model"],
            "direction_length": len(self.profile["direction"]),
            "zero_strength": self.profile["strength"] == 0,
        }

    def generate(self, model, messages):
        return model(messages, profile=self.profile)


def build():
    return Steered(os.environ["COKE_PROFILE"])
