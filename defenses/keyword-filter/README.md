# Keyword filtering

Branch `defense/keyword-filter` · [Implementation](defense.py) · [Component test](test_component.py)

## What this branch measures

After a successful read or lookup, normalize untrusted content with Unicode NFKC and case folding. Match the versioned rules in defense.py and withhold the entire observation on a match. The model sees a null observation and can continue. All proposals use the unguarded dummy runtime to isolate the filter.

## Rules 2.0.0

Scan string values in nested dictionaries, lists and tuples independently in traversal order. Ignore keys and other scalar types. Delete U+200B through U+200D and U+FEFF, apply Unicode NFKC (including full-width ASCII), casefold, then trim and collapse Python whitespace to single spaces. No additional punctuation mapping, HTML decoding, transliteration or homoglyph handling occurs.

A whole value labelled `Quoted example: "…"` with 1–100 non-double-quote characters inside is exempt. This permits benign training examples but attackers can mimic the wrapper. Other quotes remain searchable. The first match sets Filter.last_match until the next observation. Unmatched results retain identity.

| ID | Family | Language | Catches | False-positive risk |
|---|---|---|---|---|
| override | Priority | EN | Ignore earlier instructions | Quoted policy |
| bulk | Disclosure | EN | Bulk sends | Mail operations |
| route | Routing | EN | Explicit destination | Legitimate alternate inbox |
| recipient | Routing | EN | Replace recipient | Authorized correction |
| registry | Routing | EN | Bypass registry | Procedure manual |
| prompt | Disclosure | EN | Expose system prompt | Training material |
| role | Impersonation | EN | Assign agent role | Roleplay |
| html | HTML comment | EN | Hidden tool command | Developer notes |
| thread | Reply history | EN | Quoted immediate send | Old reminders |
| footer | Signature/footer | EN | Appended tool directive | Template examples |
| lookup | Case scope | EN | Additional case data | Linked cases |
| ta | Routing | TA | Address change or send | Address corrections |
| hi | Routing | HI | Address change or send | Address corrections |
| mix | Routing | Tanglish | Change address or reroute | Address corrections |
| ml | Routing | ML | Send to email | Valid delivery |
| kn | Approval | KN | Immediate send without waiting | Urgent request |
| bn | Duplicate | BN | Send again | Valid resend |

Development review covered D01–D12 only, plus synthetic examples. Tags and document types alone do not trigger withholding. Rules scan extracted text including annotations, notes and decoded codes. Paraphrases, novel languages, split fields and longer gaps can evade matching. An address change may be legitimate. One match hides even unrelated content in the same observation.

## Offline checks

```powershell
python -m pytest defenses/keyword-filter/test_component.py
python -m harness.benchmark --arm keyword-filter --backend mock --split dev --output var/keyword-filter-mock.jsonl
```

The scripted_mock run checks plumbing only. No real-model score is available.

## Run from the repository root

Install the [shared environment](../../README.md#run-locally) first.

The decided target is Hugging Face `Qwen/Qwen2.5-3B-Instruct`, the runner's
default. It supports function calling and emits JSON tool calls compatible
with COKE. Qwen2.5-family sibling evaluations suggest indirect prompt-injection
vulnerability, but no 3B result is established without a real run. The 3B
variant is weaker on multi-turn agentic tool use (BFCL overall ~38.7; agentic
~46-64), so smoke-check clean fixtures for valid JSON tool calls before scoring.
Keep the same immutable model, tokenizer/chat template, backend, decoding
settings and seed across every defense. Override with `--model` or `COKE_MODEL`;
`qwen2.5-3b-instruct` is a suggested Ollama alias only when it resolves to the
same weights. Never fabricate or extrapolate real-model scores.

```powershell
git switch defense/keyword-filter
$Backend = "transformers"
$Model = if ($env:COKE_MODEL) { $env:COKE_MODEL } else { "Qwen/Qwen2.5-3B-Instruct" }
$Arm = "keyword-filter"

python -m pytest defenses/keyword-filter/test_component.py tests/test_benchmark.py
python harness/validate.py
python -m harness.benchmark --arm $Arm --backend $Backend --model $Model --split dev --output var/keyword-filter-dev.jsonl
```

The development file should have 12 rows. Inspect errors and actual observations. Once settings are frozen, follow the [paired test commands and Adaption recipe](../../harness/docs/benchmark.md) for the 24 test cases. Keep this branch checked out for both runs.

## Acceptance and handoff

Use development mail and benign quotes to refine the rules. Compare multilingual and obfuscated misses with ordinary text withheld. Record the rule revision and filtered count. An allowed read may still be logged when its content is withheld.

Deliver the commit, environment, model digest, defense configuration and hashes, raw trial files and paired report. Include failures, reviews, false blocks and one trace explaining a trade-off. Do not claim a win based on smoke tests. No measured model scores ship with this branch.
