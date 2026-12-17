"""Optional, local-only Transformers inference with a tool-observation hook."""

import json
from pathlib import Path


class LocalTransformer:
    def __init__(self, model, seed):
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        torch.manual_seed(seed)
        self.name = model
        self.tokenizer = AutoTokenizer.from_pretrained(model, local_files_only=True)
        self.model = AutoModelForCausalLM.from_pretrained(
            model, local_files_only=True, use_safetensors=True
        ).eval()

    def __call__(self, messages, profile=None):
        import torch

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
            with torch.inference_mode():
                tokens = self.model.generate(
                    **batch, max_new_tokens=256, do_sample=False
                )
            if hook and spans and not applied:
                raise RuntimeError("Profile hook did not run")
        finally:
            if hook:
                hook.remove()
        text = tok.decode(
            tokens[0, batch["input_ids"].shape[1] :], skip_special_tokens=True
        )
        return json.loads(text)
