# SQL Repair Agent

CPU-only SQL repair agent for DASE7506 Mini-Project 3. The agent uses a
perceive-plan-act loop with the official tools: `check`, `schema`,
`repair_hint`, and `submit`. It combines shared hints with projection,
predicate, aggregate, and structural SQL repairs, then selects a query using
execution feedback and the public example.

No live LLM, model weights, GPU, or training assets are required. The only
external Python dependency is `sqlglot==27.29.0`.

## Results

| Split | Correct | Accuracy | Mean charged calls |
|---|---:|---:|---:|
| Test | 197/240 | 82.08% | 5.33/8 |
| Validation | 101/120 | 84.17% | 5.48/8 |

The export in `submission/` is approximately 120 KiB.

## Project Layout

- `submission/submission.py`: agent entry point (`create_agent`)
- `submission/agent.py`: tool loop, candidate queues, and submission policy
- `submission/*_rewrites.py`: aggregate, predicate, and structural repairs
- `submission/projection.py`, `row_agreement.py`: projection repair
- `submission/distinct_repair.py`: DISTINCT variants
- `submission/repair_strategies.py`, `schema_utils.py`: local JOIN repair and
  schema helpers
- `submission/config.json`: active method configuration
- `ablations/`: controlled method-ablation configs, results, and report
- `outputs/`: official predictions and score documents

## Reproduce

From the starter archive's top-level directory:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m mp3_sql.check_data
```

Validation:

```bash
PYTHONPATH="$PWD/submission" python -m mp3_sql.predict \
  --split validation --method submission/submission.py \
  --checkpoint submission/config.json --output outputs/validation.json
python -m mp3_sql.score --split validation \
  --predictions outputs/validation.json --output outputs/validation-score.json
```

Test (all 240 tasks and all three grading instances per task):

```bash
PYTHONPATH="$PWD/submission" python -m mp3_sql.predict \
  --split test --method submission/submission.py \
  --checkpoint submission/config.json --output outputs/test.json
python -m mp3_sql.score --split test \
  --predictions outputs/test.json --output outputs/test-score.json
```

See [ablations/ABLATIONS.md](ablations/ABLATIONS.md) for controlled method
ablations and [GUIDE.md](GUIDE.md) for the full submission specification.
