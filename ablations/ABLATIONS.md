# Method-only ablation study

This is a fresh ablation of the current `submission/` implementation. No earlier
ablation results or tables were read. Only method components and the final
selection policy are varied; tool budget and task data are unchanged.

## Protocol

- Every row changes exactly one switch from `submission/config.json`.
- Predictions and scores are produced by the unmodified official `mp3_sql` tools.
- Both validation and test are evaluated on every grading instance.
- `wins/losses` are paired per-task outcomes against `full`; negative delta means
  the ablation is worse. The p-value is an exact two-sided McNemar test.
- Submission source fingerprint: `d6dc883627c4786e63dc90e53c7ef298ef42058371db1c53127fe5d92abeb2ad`.

## Results

| Method ablation | Validation | Test | Test wins/losses | Test delta | Test p | Val delta | Mean calls |
|---|---:|---:|---:|---:|---:|---:|---:|
| `full` — Full agent | 101/120 (84.17%) | 197/240 (82.08%) | 0/0 | +0 | 1.0000 | +0 | 5.33 |
| `no_hints` — No shared repair hints | 58/120 (48.33%) | 121/240 (50.42%) | 3/79 | -76 | 0.0000 | -43 | 4.26 |
| `no_local_repairs` — No local repair strategies | 101/120 (84.17%) | 195/240 (81.25%) | 0/2 | -2 | 0.5000 | +0 | 5.33 |
| `no_projection_repair` — No projection repair | 99/120 (82.50%) | 194/240 (80.83%) | 0/3 | -3 | 0.2500 | -2 | 5.44 |
| `no_distinct_repair` — No DISTINCT repair | 101/120 (84.17%) | 196/240 (81.67%) | 0/1 | -1 | 1.0000 | +0 | 4.79 |
| `no_predicate_rewrites` — No predicate rewrites | 99/120 (82.50%) | 194/240 (80.83%) | 0/3 | -3 | 0.2500 | -2 | 5.33 |
| `no_count_rewrites` — No COUNT rewrites | 100/120 (83.33%) | 195/240 (81.25%) | 0/2 | -2 | 0.5000 | -1 | 5.31 |
| `no_aggregate_repairs` — No aggregate repairs | 101/120 (84.17%) | 192/240 (80.00%) | 0/5 | -5 | 0.0625 | +0 | 5.35 |
| `no_structural_repairs` — No structural repairs | 99/120 (82.50%) | 194/240 (80.83%) | 0/3 | -3 | 0.2500 | -2 | 5.33 |
| `no_execution_feedback` — No feedback-driven repairs | 85/120 (70.83%) | 171/240 (71.25%) | 0/26 | -26 | 0.0000 | -16 | 4.33 |
| `no_match_signal` — Ignore example match for selection | 83/120 (69.17%) | 157/240 (65.42%) | 1/41 | -40 | 0.0000 | -18 | 7.34 |

## Reading the results

The shared hint is the dominant candidate source: removing it causes the
largest loss by a wide margin. The execution-feedback loop and the
example-match selection policy are also central. The remaining repair
families have smaller effects, but each contributes correct tasks without
reducing accuracy anywhere in this study.

Small per-family effects should be reported as measured task counts, not as
evidence that a family is useless. The paired wins/losses distinguish a real
tradeoff from a configuration that simply makes the full agent worse.

## Reproduce

```bash
source .venv/bin/activate
python ablations/run_ablations.py --splits validation,test
```

Generated files: `ablations/configs/`, `ablations/results/`,
`ablations/summary.json`, and this report.
