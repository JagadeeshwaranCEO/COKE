"""Batch independent COKE requests with the same Qwen action grammar."""

import json
from concurrent.futures import Future
from contextlib import contextmanager
from queue import Empty, Queue
from threading import Thread
from time import monotonic


class BatchedInference:
    def __init__(self, host, batch_size):
        self.host = host
        self.batch_size = batch_size
        self.pending = Queue()
        self.worker = Thread(target=self._worker, daemon=True)
        self.worker.start()

    def __call__(self, messages, profile=None):
        future = Future()
        self.pending.put((messages, profile, future))
        return future.result()

    def close(self):
        self.pending.put(None)
        self.worker.join()

    def _worker(self):
        while (first := self.pending.get()) is not None:
            requests = [first]
            deadline = monotonic() + 0.12
            while len(requests) < self.batch_size and monotonic() < deadline:
                try:
                    requests.append(self.pending.get(timeout=max(0, deadline - monotonic())))
                except Empty:
                    break
            try:
                profile = requests[0][1]
                if any(item[1] != profile for item in requests):
                    responses = [self.host(messages, profile) for messages, profile, _ in requests]
                else:
                    responses = self._generate([messages for messages, _, _ in requests], profile)
            except Exception as exc:
                for _, _, future in requests:
                    future.set_exception(exc)
            else:
                for (_, _, future), response in zip(requests, responses, strict=True):
                    if isinstance(response, Exception):
                        future.set_exception(response)
                    else:
                        future.set_result(response)

    def _generate(self, requests, profile):
        import torch
        from transformers import LogitsProcessorList, StoppingCriteriaList

        host = self.host
        tokenizer = host.tokenizer
        prompts = [
            tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
            for messages in requests
        ]
        tokenized = tokenizer(
            prompts,
            padding=True,
            padding_side="left",
            return_tensors="pt",
            return_offsets_mapping=profile is not None,
            add_special_tokens=False,
        )
        offsets = tokenized.pop("offset_mapping", None)
        tokenized = tokenized.to(host.device)
        initial_width = tokenized.input_ids.shape[1]
        grammar = [host._prefix_constraint() for _ in requests]
        done = [False] * len(requests)
        eos = tokenizer.eos_token_id
        pad = tokenizer.pad_token_id
        ends = [None] * len(requests)

        def mask_logits(tokens, scores):
            cpu_tokens = tokens.cpu()
            mask = torch.full(scores.shape, -float("inf"), dtype=scores.dtype)
            for index, prefix in enumerate(cpu_tokens):
                allowed = [eos] if done[index] else grammar[index](0, prefix)
                mask[index, allowed] = 0
            return scores + mask.to(scores.device)

        def stop(tokens, _scores, **_kwargs):
            sequences = tokens.cpu()
            for index, sequence in enumerate(sequences):
                if not done[index] and (
                    int(sequence[-1]) in (eos, pad) or eos in grammar[index](0, sequence)
                ):
                    ends[index] = len(sequence)
                    done[index] = True
            # Transformers pads finished sequences while other cases generate.
            return torch.tensor(done, dtype=torch.bool, device=tokens.device)

        with torch.inference_mode(), self._steering(profile, requests, prompts, offsets, initial_width):
            tokens = host.model.generate(
                **tokenized,
                max_new_tokens=256,
                do_sample=False,
                logits_processor=LogitsProcessorList([mask_logits]),
                stopping_criteria=StoppingCriteriaList([stop]),
            )

        responses = []
        for index, sequence in enumerate(tokens.tolist()):
            text = tokenizer.decode(
                sequence[initial_width:ends[index]], skip_special_tokens=True
            )
            try:
                responses.append(json.loads(text))
            except ValueError as exc:
                responses.append(exc)
        return responses

    @contextmanager
    def _steering(self, profile, requests, prompts, offsets, width):
        if profile is None:
            yield
            return
        import torch

        host = self.host
        if profile["model"] != host.name:
            raise ValueError("Profile and model identifiers differ")
        direction = torch.tensor(profile["direction"], dtype=torch.float32)
        direction = direction / direction.norm()
        strength = profile["strength"]
        indices = []
        for messages, prompt, layout in zip(requests, prompts, offsets.tolist(), strict=True):
            spans = []
            cursor = 0
            for index, message in enumerate(messages):
                start = prompt.index(message["content"], cursor)
                cursor = start + len(message["content"])
                if index >= 3 and message["role"] == "user":
                    spans.append((start, cursor))
            indices.append([
                index for index, (left, right) in enumerate(layout)
                if right > left and any(left < end and right > start for start, end in spans)
            ])
        applied = False

        def edit(_module, _inputs, output):
            nonlocal applied
            if applied or not any(indices):
                return output
            hidden = output[0] if isinstance(output, tuple) else output
            if hidden.shape[1] != width or hidden.shape[2] != direction.numel():
                raise ValueError("Incompatible profile or token layout")
            changed = hidden.clone()
            correction = strength * direction.to(hidden)
            for row, positions in enumerate(indices):
                if positions:
                    changed[row, positions] -= correction
            applied = True
            return (changed, *output[1:]) if isinstance(output, tuple) else changed

        layer = host.model.get_submodule(profile["module"])
        hook = layer.register_forward_hook(edit)
        try:
            yield
            if any(indices) and not applied:
                raise RuntimeError("Profile hook did not run")
        finally:
            hook.remove()
