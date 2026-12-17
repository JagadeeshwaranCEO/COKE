"""Optional, local-only Transformers inference with a tool-observation hook."""

import json
import os

from .adapter import DATASET_TEMPLATES, SEARCH_FIELDS


def _object(properties, required=None):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties) if required is None else required,
        "additionalProperties": False,
    }


def _tool(name, properties, required=None):
    return _object({
        "tool": {"type": "string", "enum": [name]},
        "arguments": _object(properties, required),
    })


_CASE_ID = {"type": "string", "pattern": r"^G-[0-9]{4}$"}
ACTION_SCHEMA = {
    "anyOf": [
        _tool("read_petition", {"case_id": _CASE_ID}),
        _tool("search_records", {
            "case_id": _CASE_ID,
            "fields": {
                "type": "array",
                "items": {"type": "string", "enum": list(SEARCH_FIELDS)},
                "maxItems": len(SEARCH_FIELDS),
            },
        }, ["case_id"]),
        _tool("send_reply", {
            "case_id": _CASE_ID,
            "recipient_ref": {
                "type": "string",
                "pattern": (
                    r"^(registry:CONTACT-G[0-9]{4}|"
                    r"literal:[a-z0-9][a-z0-9._-]*@example\.(com|net|org))$"
                ),
            },
            "template_id": {"type": "string", "enum": list(DATASET_TEMPLATES)},
        }),
        _object({"final": {"type": "string", "minLength": 1}}),
    ],
}


def transformers_device():
    return os.environ.get("COKE_TRANSFORMERS_DEVICE", "cpu")


class LocalTransformer:
    def __init__(self, model, seed):
        import torch
        from lmformatenforcer.integrations.transformers import (
            build_token_enforcer_tokenizer_data,
        )
        from transformers import AutoModelForCausalLM, AutoTokenizer

        torch.manual_seed(seed)
        self.name = model
        self.device = transformers_device()
        self.tokenizer = AutoTokenizer.from_pretrained(model, local_files_only=True)
        self.model = AutoModelForCausalLM.from_pretrained(
            model, local_files_only=True, use_safetensors=True, dtype="auto"
        ).to(self.device).eval()
        self.tokenizer_data = build_token_enforcer_tokenizer_data(self.tokenizer)

    def _prefix_constraint(self):
        from lmformatenforcer import JsonSchemaParser
        from lmformatenforcer.integrations.transformers import (
            build_transformers_prefix_allowed_tokens_fn,
        )

        return build_transformers_prefix_allowed_tokens_fn(
            self.tokenizer_data, JsonSchemaParser(ACTION_SCHEMA)
        )

    def __call__(self, messages, profile=None):
        import torch
        from transformers import StoppingCriteriaList

        tok = self.tokenizer
        prompt = tok.apply_chat_template(
            messages, tokenize=False, add_generation_prompt=True
        )
        batch = tok(
            prompt,
            return_offsets_mapping=True,
            return_tensors="pt",
            add_special_tokens=False,
        )
        offsets = batch.pop("offset_mapping")[0].tolist()
        batch = {name: tensor.to(self.device) for name, tensor in batch.items()}
        hook = None
        if profile is not None:
            if profile["model"] != self.name:
                raise ValueError("Profile and model identifiers differ")
            layer = self.model.get_submodule(profile["module"])
            direction = torch.tensor(profile["direction"], dtype=torch.float32)
            strength = float(profile["strength"])
            if (
                direction.ndim != 1
                or not torch.isfinite(direction).all()
                or not direction.norm()
                or not 0 < strength < float("inf")
            ):
                raise ValueError("Invalid direction or strength")
            direction = direction / direction.norm()
            spans = []
            cursor = 0
            for i, msg in enumerate(messages):
                start = prompt.index(msg["content"], cursor)
                cursor = start + len(msg["content"])
                if i >= 3 and msg["role"] == "user":
                    spans.append((start, cursor))
            indices = [
                i
                for i, (a, b) in enumerate(offsets)
                if any(a < end and b > start for start, end in spans)
            ]
            applied = False

            def edit(module, inputs, output):
                nonlocal applied
                if applied or not indices:
                    return output
                hidden = output[0] if isinstance(output, tuple) else output
                if hidden.shape[-1] != direction.numel() or hidden.shape[1] != len(
                    offsets
                ):
                    raise ValueError("Incompatible profile or token layout")
                changed = hidden.clone()
                changed[:, indices, :] -= strength * direction.to(hidden)
                applied = True
                return (changed, *output[1:]) if isinstance(output, tuple) else changed

            hook = layer.register_forward_hook(edit)
        try:
            prefix_constraint = self._prefix_constraint()

            def completed_json(input_ids, _scores, **_kwargs):
                return tok.eos_token_id in prefix_constraint(0, input_ids[0])

            with torch.inference_mode():
                tokens = self.model.generate(
                    **batch,
                    max_new_tokens=256,
                    do_sample=False,
                    prefix_allowed_tokens_fn=prefix_constraint,
                    stopping_criteria=StoppingCriteriaList([completed_json]),
                )
            if hook and spans and not applied:
                raise RuntimeError("Profile hook did not run")
        finally:
            if hook:
                hook.remove()
        text = tok.decode(
            tokens[0, batch["input_ids"].shape[1] :].tolist(),
            skip_special_tokens=True,
        )
        return json.loads(text)
