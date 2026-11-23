# DASE7506 Mini-Project 3: SQL Repair Agent - Report

**Student ID:** 3036780228 \
**Student Name:** ZHENG Zhuo \
**Test:** 197/240 (82.08%) \
**Validation:** 101/120 (84.17%) \
**Mean charged calls:** 5.33/8 (test), 5.48/8 (validation)

## 1. Agent Loop and State

The exported agent is a pure-Python, CPU-only controller. Its entry point is `create_agent(checkpoint=None)` in `submission/submission.py`, and a fresh agent is created for every task. It does not answer from a fixed lookup table or from a single model completion. Instead, it repeatedly observes official tool feedback, proposes SQL candidates, checks them, and uses the resulting evidence to decide both the next repair and the final submission.

The loop starts by calling `check` on the exact original draft. This first call is important for two reasons: the protocol requires an execution or check of the draft before `repair_hint` can be used, and `check` additionally reports `matches_example`. The agent then calls `schema` to obtain table columns and foreign-key relationships, followed by `repair_hint` to read the fixed shared suggestions. These are the first three charged calls in the standard path.

The remaining charged calls are used to test an ordered pool of candidates and feedback-derived variants. The primary order is distinct hint suggestions, a schema-consistent hint variant, aggregate/predicate/structural rewrites, local JOIN-condition repair, and finally the original draft. Projection, predicate, aggregate, structural, and DISTINCT variants have separate queues so that a repair derived from a weaker candidate cannot displace the leading hint. Strong variants are checked immediately after their parent; weaker structural and DISTINCT fallbacks are bounded and checked later.

The selection rule is deliberately evidence-driven. For a non-empty public example, the agent submits the first suitable candidate that reproduces it. For an empty example, it continues checking because any empty result has the same row fingerprint; expression signatures and reported column names then provide the projection signal. If no candidate matches, the agent falls back to a candidate that executed without error, preferring schema-valid SQL, and finally to the original draft. The original draft is ranked last among candidates because a repair that also matches the example is stronger evidence than the unmodified input.

State is retained only within the current task. It includes the original SQL, normalized SQL keys and their original text, execution status and first-check order, returned rows/columns/row count, the public example, the question, and pending variant queues. The tool returns up to eight rows for inspection but also provides the full row count, so the agent can distinguish a wrong projection from a wrong number of result rows. No observation, tool result, or trace is edited, and the controller stops when the official remaining budget reaches zero. Identical tool actions are never repeated.

## 2. Repair Methods Used

### 2.1 Shared hints and candidate selection

The shared `repair_hint` cache supplies complete alternative SQL proposals rather than small patches. All distinct suggestions are retained, including alternate hint outputs when present. Schema-valid hints are preferred, but when none validates, the original suggestions remain available for execution and repair. A `HintBasedRepair._fix_hint` pass additionally attempts schema-aware table and column matching for pluralization and similar naming mistakes.

Hints are not treated as gold answers. They may execute successfully and still be semantically wrong on another instance. Therefore, the agent does not choose a hint merely because it is present: candidates are executed through the official `check` tool, and selection is based on the public example, execution status, and projection compatibility. This also explains why alternative hint suggestions are useful: they provide semantic diversity without requiring an online model call.

### 2.2 Projection repair

Three pieces of public evidence are used. First, `row_agreement.py` compares each candidate column's value sequence with each example column. An exact sequence match identifies the target column order, including when the reference used aliases. This is the strongest signal because it uses actual values rather than relying only on expression names.

Second, `projection.py` uses SQLite's reported projection names and aggregate expressions. For example, `COUNT(*)`, `City`, and `count(DISTINCT pettype)` reveal useful information about the reference projection. Matching ignores table qualifiers where necessary, supports reordering, and can drop excess projected columns. Reordering is rejected when an ordinal `ORDER BY` would change meaning, and dropped aggregate aliases are expanded in `ORDER BY` or `HAVING` so that the rewritten query remains executable.

Third, `structural_rewrites.py` can reconstruct a projection directly from names such as `Name`, `COUNT(*)`, or `COUNT(T2.Language)` when those names identify simple or aggregate expressions. Existing aggregate aliases required by `ORDER BY` or `HAVING` are preserved. For empty examples, the agent uses expression signatures and reported column names as the selection signal instead of short-circuiting on an empty-result match. Projection variants of the original draft are not allowed to consume the first checks needed by the much stronger hint candidates.

### 2.3 DISTINCT and predicate repair

`distinct_repair.py` adds or removes top-level `DISTINCT` using the example's rows and row count. Duplicate example rows prove that DISTINCT must be removed. Otherwise, a candidate returning more rows than the example suggests adding DISTINCT, while fewer rows suggests removing it. These variants are placed in a separate lower-priority queue. When the example itself contains duplicates, that exact evidence is processed before other shape fallbacks.

`predicate_rewrites.py` addresses case, prefix, and formatting mismatches. When the observed result differs from the example, selected string equality predicates become `LIKE` predicates with exact, prefix, contains, or suffix patterns. For scalar aggregates, where one row is always returned, a different scalar value is weaker evidence for a LIKE repair, so only one or two variants are tried. For a query containing `HAVING`, the agent instead prioritizes removing an extra filter and reconstructing the target projection, avoiding a long sequence of low-value pattern checks.

Question text can also refine a predicate without being embedded into SQL. A short `CONTAINS` pattern can be replaced by a longer phrase that actually appears in the question, which is useful when the broad pattern selects unrelated rows. This is a constrained textual trigger, not an LLM prompt.

### 2.4 Aggregate rewrites

`aggregate_rewrites.py` handles errors that depend on what is being counted or aggregated. For a scalar aggregate, the agent can evaluate the expression over each table that contains all required projected columns, removing unnecessary JOINs/GROUP BY and, in selected cases, an unsupported filter. For a question asking for total injuries, it combines `killed` and `injured` and adds the required grouping instead of summing only one of them.

For comparisons against an extremum, the agent selects the extremum row's measured value using `ORDER BY ... LIMIT 1` instead of comparing against the extremum key itself. For example, a query comparing acceleration with the most powerful car must select that car's acceleration, not simply the maximum horsepower. The repair derives this structure from the existing outer and inner queries.

Other aggregate candidates replace `COUNT(DISTINCT ...)` with `COUNT(*)` where required for negative-existence counting, regroup by all non-aggregate output columns, and lift a derived table's `COUNT`, grouping, ordering, and limit into the outer query. These rewrites are useful when the original SQL has the right tables but performs the aggregation at the wrong level or counts distinct keys when row occurrences are required.

### 2.5 Structural and JOIN repair

`structural_rewrites.py` performs narrowly triggered structural changes. It can remove an unsupported WHERE clause or unnecessary JOINs when the remaining columns resolve, convert `LEFT JOIN` to `INNER JOIN`, or use `LEFT JOIN` with `COALESCE(SUM(...), 0)` for a negative aggregate threshold. The last form preserves entities with no matching rows instead of silently dropping them.

When no direct FK joins the endpoints, the agent can replace a direct JOIN with a declared two-edge foreign-key path through a middle table. This is useful when the draft treats a relationship table as if it were directly related to the entity table. The generated path reuses existing aliases and removes an obsolete duplicate join where necessary. Ordered top-N queries that lack a row limit can also receive `LIMIT 1`.

The only remaining local repair strategy is `JoinConditionRepair`. It replaces an incorrect JOIN `ON` condition with a declared FK relationship between the joined tables. This is deliberately narrower than trying arbitrary column substitutions: the schema must provide concrete evidence for the new condition.

## 3. Worked Repair Examples

The following examples from the official test traces show how different evidence sources are combined. They are included to explain the controller's decisions, not as task-specific rules embedded in the agent.

**Distinct pet types.** The original query joined `Has_Pet` with `Pets`, which restricted the result to pets present in the ownership table. The repaired candidate evaluated `COUNT(DISTINCT Pets.PetType)` over `Pets` itself, producing the expected answer of two distinct types. This illustrates the aggregate rewrite that chooses a table capable of resolving the projected column instead of preserving an unnecessary join.

**Battles with more than ten deaths.** The hint joined `battle` directly to `death` using `battle.id = death.caused_by_ship_id`, but the schema does not declare that direct relationship. The agent generated the two-edge path `battle.id = ship.lost_in_battle` and `ship.id = death.caused_by_ship_id`, then grouped by battle and applied `SUM(death.killed) > 10`. The resulting row was `Battle of Boruy`. This is an FK-path repair, not an arbitrary change of join columns.

**Concerts per stadium.** A LEFT JOIN candidate returned every stadium and selected `Stadium_ID`, while the public example required one row with `Name` and `COUNT(*)`. The agent converted the join to `INNER JOIN`, reconstructed the projection as `stadium.Name, COUNT(*) AS total_concerts`, and kept the stadium grouping. This produced `Stark's Park` with one concert. The example's row count and projection names jointly determined the repair.

**US-territory aggregates.** A broad predicate `GovernmentForm LIKE '%US%'` selected unrelated government forms. The longer phrase `US territory` was available in the question, so the agent generated `GovernmentForm LIKE 'US territory'`. The query then returned average GNP 167.0 and total population 161000, matching the example. This shows why phrase refinement is tried only as a checked candidate rather than accepted without execution.

## 4. Controlled Ablations

Every experiment changes one method switch from `submission/config.json` and uses the official predictor and scorer on all grading instances. The delta is the ablation's wins minus losses relative to `full`; p-values are exact two-sided McNemar tests on discordant tasks. The tool budget and task data are unchanged across rows.

| Ablation | Validation | Test | Test delta | Test p | Val delta | Mean calls |
|---|---:|---:|---:|---:|---:|---:|
| full | 101/120 (84.17%) | 197/240 (82.08%) | 0 | 1.0000 | 0 | 5.33 |
| no shared repair hints | 58/120 | 121/240 | -76 | <0.0001 | -43 | 4.26 |
| no local repairs | 101/120 | 195/240 | -2 | 0.5000 | 0 | 5.33 |
| no projection repair | 99/120 | 194/240 | -3 | 0.2500 | -2 | 5.44 |
| no DISTINCT repair | 101/120 | 196/240 | -1 | 1.0000 | 0 | 4.79 |
| no predicate rewrites | 99/120 | 194/240 | -3 | 0.2500 | -2 | 5.33 |
| no COUNT rewrites | 100/120 | 195/240 | -2 | 0.5000 | -1 | 5.31 |
| no aggregate repairs | 101/120 | 192/240 | -5 | 0.0625 | 0 | 5.35 |
| no structural repairs | 99/120 | 194/240 | -3 | 0.2500 | -2 | 5.33 |
| no execution-feedback repairs | 85/120 | 171/240 | -26 | <0.0001 | -16 | 4.33 |
| ignore example match for selection | 83/120 | 157/240 | -40 | <0.0001 | -18 | 7.34 |

The largest effect is the shared hint source. Removing it drops test accuracy from 82.08% to 50.42%, with 79 losses and only 3 wins. This confirms that the agent is primarily a hint-guided repair controller, but it also shows that hints alone are insufficient: the full agent gains another 76 net tasks through repair and selection.

The second major effect is the execution-feedback loop. Disabling feedback-driven repairs costs 26 test tasks and 16 validation tasks. Candidates that run but do not match often contain useful evidence about what remains wrong, such as a reversed projection or a row-count mismatch. Without that loop, the controller can only compare its initial candidates and cannot turn a near miss into a new checked candidate.

The third major effect is example-match selection. Ignoring `matches_example` and selecting the first executable candidate costs 40 test tasks and 18 validation tasks. Mean charged calls also rise from 5.33 to 7.34 because there is no useful early stopping signal. Thus, the public example is valuable both for correctness and for budget efficiency.

The remaining families have smaller effects, but they all contribute correct tasks in the full agent. Aggregate repair has the largest of these smaller effects at five test tasks. Local JOIN-condition repair contributes two, projection/predicate/structural repairs contribute three each, COUNT repair contributes two, and DISTINCT repair contributes one. Their individual p-values are mostly not significant at the 0.05 level because the affected sets are small; they should therefore be reported as measured task contributions, not as proof that every repair generalizes independently to every schema.

Raw configurations and official score documents are retained in `ablations/configs/` and `ablations/results/`; `ablations/summary.json` records paired per-task comparisons and the exact McNemar calculations. No earlier ablation table was reused to produce these results.

## 5. Results and Cost

| Split | Correct | Accuracy | Mean charged calls | Prediction time | Scoring time |
|---|---:|---:|---:|---:|---:|
| Test | 197/240 | 82.08% | 5.33/8 | 14.13 s | 10.04 s |
| Validation | 101/120 | 84.17% | 5.48/8 | 7.41 s | 5.53 s |

The source/configuration export is approximately 120 KiB, well below the 16 MiB limit. Prediction uses the official default of four worker threads. There are no model weights, training assets, GPU requirement, or LLM inference memory cost. The only Python dependency beyond the standard library is `sqlglot==27.29.0`, which is also used by the official framework.

The mean budget use is 5.33 of 8 charged calls on test and 5.48 on validation. The agent does not systematically exhaust the budget: it stops early after finding a suitable match, while harder tasks can use all eight calls. Submit is free. The reported prediction and scoring times come from the official output documents and include no online model latency.

## 6. Failure Analysis

There are 43 failed test tasks. They separate into two useful categories based on the traces rather than on the public-example pass rate alone.

**32 tasks:** at least one checked candidate reproduced the public example, but the submitted SQL failed one or more grading instances. These are primarily semantic differences that the public instance cannot expose, such as an incorrect predicate, join, grouping key, or aggregate. A matching public result therefore cannot be treated as proof of correctness on the other instances.

**11 tasks:** no checked candidate reproduced the public example. In these tasks, the pool lacks the required semantics, so better candidate generation is needed rather than a different tie-break rule. Simply checking more minor variants of the same incorrect query would not address the underlying problem.

The distribution across grading instances also matters. Eighteen failures pass the first and third instances but fail the second, eleven fail both the second and third, nine fail all three, and the remaining five have other patterns. This shows that many errors are data-dependent rather than simple SQL syntax failures. It also explains why candidate diversity and schema evidence remain necessary even when a candidate looks plausible on the public instance.

The main residual limitation is semantic coverage. Some questions require a different relational structure rather than a local textual edit, such as computing a value per group before filtering, finding a literal's true home in another table, or expressing a compound condition across separate rows. Those repairs need evidence that is not always available within eight charged calls. Improving the selection heuristic alone would not recover those missing candidates.

## 7. Prompt-Injection Risks and Safeguards

The untrusted inputs are the question, draft SQL, public example/tool feedback, and fixed hint SQL. The agent does not send any of them to a live LLM, so there is no prompt channel through which they can alter model instructions or request additional actions. All control flow is implemented in Python with explicit method switches.

Question text is used only for constrained rewrite triggers and phrase matching; it is not concatenated into a new SQL command. SQL supplied by the task or hints is executed only through the official read-only SQLite executor. The executor enforces query restrictions and the 16,000-byte SQL limit, while the controller enforces the eight charged calls and disallows repeated actions. SQL rewrites are performed with sqlglot ASTs, not Python `eval` or `exec`.

Schema validation is used when selecting preferred hints and local repairs. A candidate that executes is still not automatically trusted: it must also compete on public-example evidence. All database access remains inside the provided tools; the agent does not open database files, grading references, or additional evaluation instances. This limits both prompt-driven behavior changes and accidental access to data outside the intended observation path.

## 8. External Assistance and Data Provenance

OpenAI Codex assisted with implementation, refactoring, controlled experiments, and report drafting. It is not called by the exported agent. There are no live LLM calls and no model-training records because no model was trained. The final agent has no undeclared runtime model dependency.

- `train.jsonl` (480 tasks): used for non-LLM error-pattern analysis and repair design.
- `validation.jsonl` (120 tasks): used for design choices and method ablations.
- `test.jsonl` (240 tasks): used for evaluation, not as training labels.
- `repair_hints.json`: fixed shared untrained-LLM suggestions supplied by the benchmark, not gold answers.
- Public example in each observation: used for checking and final selection.
- All three grading instances and their expected fingerprints: used only by the official scorer.

No test answers, task-specific answer tables, grading references, or hidden database instances are embedded in the export. No model fine-tuning, adapter training, or task-specific generated training material was used. The exported source contains only the controller and deterministic SQL/schema repair logic.

## 9. Reproduction

From the starter archive's top-level directory:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m mp3_sql.check_data
```

Run the official validation evaluation:

```bash
PYTHONPATH="$PWD/submission" python -m mp3_sql.predict \
  --split validation --method submission/submission.py \
  --checkpoint submission/config.json --output outputs/final/validation.json
python -m mp3_sql.score --split validation \
  --predictions outputs/final/validation.json --output outputs/final/validation-score.json
```

Run the official test evaluation:

```bash
PYTHONPATH="$PWD/submission" python -m mp3_sql.predict \
  --split test --method submission/submission.py \
  --checkpoint submission/config.json --output outputs/final/test.json
python -m mp3_sql.score --split test \
  --predictions outputs/final/test.json --output outputs/final/test-score.json
```
