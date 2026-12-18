# Benchmark runners

Run from the repo root (after `pip install -e ".[dev]"` and the backend you need).

## Main harness benchmark (per arm)

```powershell
python -m harness.benchmark --arm baseline --backend transformers --model Qwen/Qwen2.5-3B-Instruct --split test --seed 42 --output var/base-test.jsonl
python -m harness.benchmark --arm gateway  --backend transformers --model Qwen/Qwen2.5-3B-Instruct --split test --seed 42 --output var/gateway-test.jsonl
python -m harness.report var/base-test.jsonl var/gateway-test.jsonl
```

Arms: `baseline`, `keyword-filter`, `prompt-hardening`, `classifier`, `llm-judge`, `gateway`, `activation-steering`, `combined` (see each `defenses/<arm>/README.md` for prerequisites).

## AgentDojo smoke

```powershell
python -m harness.agentdojo_runner smoke --output-dir harness/results
```

## Scripted mock (plumbing only, not model evidence)

```powershell
python -m harness.run_mock --output-dir var/paired-mock
```

## Notes

- Benchmark hardware used for the reported runs: 20-core CPU, 1x RTX PRO 6000 Blackwell 96GB GPU.
- Keep model id, weights revision, backend, decoding, seed, and dataset version identical across compared arms.
