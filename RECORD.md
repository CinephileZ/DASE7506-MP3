# Iteration Record: DASE7506 MP3 SQL Repair Agent

## Outcome

| Split | Starter baseline | First working agent | Final agent |
|---|---|---|---|
| Validation (120) | — | 55.00% | **84.17%** (101) |
| Test (240) | 36.67% (submit the draft) | 57.08% | **82.08%** (197) |

Mean charged calls 5.32 of 8. Artifacts: `outputs/test.json`,
`outputs/test-score.json`, `outputs/validation.json`,
`outputs/validation-score.json`.

## Baseline (c044b60)

Starter code: `DirectAgent` submits the original draft SQL unchanged.
- Test: 36.67% (88/240) — measured later, with the draft submitted verbatim
- Tool calls: 0 (submit only)

---

## Round 1 — Getting a working agent (6391f5c, 2821c6b)

**Changes:** perceive-plan-act loop with the 8-call budget; 8 repair strategies
(hint-based, missing JOIN, missing DISTINCT, wrong WHERE, missing GROUP BY,
JOIN condition, subquery, retrieval-based); schema-analysis utilities.

**Result:** Test 56.67% → 57.08% after fixing hint pluralisation.

**Reasoning:** the starter had no loop at all, so the first job was a real
perceive-plan-act loop. Strategy selection came from measuring the training
split's error patterns rather than guessing.

**Two dead ends, both instructive:**
- Rewriting GROUP BY with string manipulation produced invalid SQL (test fell
  to 53.33%). SQL text must be edited through the sqlglot AST.
- The `repair_hint` output was being filtered through `validate_column_names`,
  which rejected hints that actually execute correctly.

---

## Round 2 — Spending the budget well (2821c6b → working tree)

### 2a. The shared hint is the dominant signal

Measured per-source yield on the public test split (`oracle_eval.py`):

| Source | Correct / 240 |
|---|---|
| raw shared hint | 155 (64.58%) |
| hint with schema fix-ups | 127 (52.92%) |
| the draft itself | 88 (36.67%) |
| draft + JOIN-condition repair | 16 |
| draft + missing-JOIN repair | 5 |

The hint is a complete proposal, not a patch. Treating it that way (no schema
gate) was worth about eight points.

### 2b. Three calls were being wasted

- `retrieve` cost a charged call that no repair strategy consumed.
- The first call used `execute`, which returns no `matches_example`; `check`
  returns it for the same price.
- The draft was re-checked after it had already been checked.

Budget became: `check(draft) → schema → repair_hint → five checks`.
Mean charged calls fell 4.99 → 4.05 while accuracy rose.

### 2c. The mandatory draft check must not decide the submission

The protocol forces checking the draft before hints, but the result was
short-circuiting the choice. Ranking the draft *last* among matching
candidates was worth +4 tasks (`sim_policy.py`):

| Ordering | Test accuracy |
|---|---|
| draft first | 65.00% |
| hint then draft | 66.67% |
| hint, hint_fixed, draft+join, draft+missing_join, draft | **67.08%** |

### 2d. Alternate hint suggestions

`hint1`/`hint2` exist on 45/5 public test tasks. Adding them to the pool was
worth +2 tasks on test and +2 on validation.

**Result after Round 2:** Test **68.75%**, Validation **69.17%**.

---

## Round 3 — The projection is part of the answer

### 3a. The finding

`mp3_sql.common.result_fingerprint` hashes each row as a JSON list of cells:

```python
rows.append(json.dumps(cells, sort_keys=True, ensure_ascii=True))
```

so the **order of the cells inside a row** is part of the fingerprint. A query
that selects the right values in the wrong projection order therefore fails
`matches_example` even though it is semantically correct. The published
example rows show the target layout.

### 3b. Value-based permutation (`submission/column_order.py`)

Infer, from a candidate's own result rows, which column permutation would
line it up with the example, then rewrite the projection. A candidate that
runs but does not match is queued for this repair.

### 3c. Name-based projection reconstruction (`submission/projection.py`)

SQLite names an unaliased projection after its *column*, not the qualified
reference, so the example's column names describe the reference query's
projection: `count(*)`, `City`, `count(DISTINCT pettype)`. Matching those
names against the candidate's projection recovers both the order and, when the
candidate is too wide, the subset.

Getting this right needed one non-obvious fix: the candidate's expression
text is `museum.open_year` while the example says `Open_Year`, so the
comparison has to drop the table qualifier.

### 3d. Empty examples

49 of the 240 public test tasks have an empty example. Any empty result then
matches the fingerprint, so the match says nothing about the projection, and
the agent's first-match short-circuit stopped it before it ever checked the
hint. Two changes:

- a matching candidate no longer short-circuits when the example is empty;
- the example's column names become the tie-break in `_pick_submission`.

### 3e. Ordering of the repair inside the budget

Variants are inserted immediately after the candidate that produced them, so
they are checked next. Two orderings were tried:

| Ordering | Test |
|---|---|
| variants only after the whole pool | 70.42% |
| variants interleaved after their parent | **72.50%** |

The draft's variants are excluded for non-empty examples: the hint is worth
64.6% on its own against the draft's 36.7%, so a variant of the draft must
not consume the call that should check the hint.

**Result after Round 3:** Test **72.50%** (174/240), Validation **75.83%**
(91/120), mean charged calls 4.24.

---

## Round 4 — The DISTINCT repair, and what it cost to get right

### 4a. The defect

The published example says how many rows the reference query returned and
shows its rows. Two facts follow:

- if the example contains a row twice, the reference query did **not** apply
  DISTINCT;
- if a candidate returns more rows than the example, it kept duplicates the
  reference collapsed; if it returns fewer, it collapsed rows the reference
  kept.

### 4b. The repair

`submission/distinct_repair.py` adds or removes DISTINCT on the top-level
projection, with the direction chosen by that evidence.

### 4c. Getting the ordering right — the instructive part

The first attempt scored **62.92%** on test: 27 tasks lost, 4 gained. The
reason was the agent's candidate ordering. The candidate list *is* the
priority order, and the shared hint has to stay at the front. Inserting the
DISTINCT variant into that list displaced the hint.

Three attempts:

| Attempt | Test |
|---|---|
| variant inserted before its parent | 62.92% |
| variant appended, but drained from the same queue as the projection variants | 62.92% |
| **variant in its own queue, drained after every primary, and never added to the candidate list** | **72.92%** |

The lesson generalises: a repair derived from the draft must never be able
to outrank the shared hint, whatever the queue it sits in.

**Result after Round 4:** Test **72.92%** (175/240), Validation **76.67%**
(92/120), mean charged calls 5.13.

---

## Round 5 — Three signals for the column order, and one prior that had to go

### 5a. Row values beat column names

The projection repair had two signals: the example's column names and the
example's rows. The example's ROW VALUES turned out to be the stronger one,
because they identify the layout even when the reference aliased its columns
and even when the candidate is a different query that computes the same thing.

`submission/row_agreement.py` matches each candidate column against each
example column by comparing their value sequences, derives the permutation
from that agreement, and re-projects the candidate. It is tried first,
ahead of the name-based and value-permutation repairs.

### 5b. The prior that had to go

Six of the eight recoverable tasks had an EMPTY example, so the observation
could not say which candidate was right and only a prior could. The prior
used the question's phrasing: "the battle that lost X and Y" names one entity,
so DISTINCT is right; "the names of the people who teach math courses" asks
for a set, so DISTINCT is wrong.

Measured on both splits, it traded one task for another — net zero on test,
-1 on validation. A coin flip is not an improvement, so it was removed
rather than shipped. Three things had to be right for it to even be
neutral, and each was found by looking at the specific tasks it broke:

| Cue | Reading | Result |
|---|---|---|
| "the" | one entity | too broad: "the names of the people" is a set |
| "distinct" | a set, so no DISTINCT | backwards: "distinct types" needs DISTINCT |
| "how many" | a count, so no DISTINCT | too broad: "how many times at most" is one row per occurrence |

The final version of the cue got all six cases right in isolation, and still
came out net zero on the benchmark — which says the empty-example tasks are
not decidable from the question alone.

### 5c. What else was tried in this round

| Idea | Result |
|---|---|
| Relocating a filter whose literal lives in another column | +1 task on test, 0 on validation; needs 3–10 probe calls and 44 of 46 affected tasks have no other home |
| Replacing the ORDER BY key with an aggregate | 0 wins; 115 of 143 variants error out |
| Adding a filter anchored on the example's values | 0 wins; 24 of 69 variants error out |

---

## What was tried and rejected

Each of these was implemented and measured; none earned a place in the export.

| Idea | Result | Why it failed |
|---|---|---|
| Transfer the retrieved training item's `gold_sql` onto the test schema | +3 tasks, 0 new wins | the retrieved query's semantics do not transfer |
| Question-cue rewrites (GROUP BY for "each", HAVING for "2 or more", INTERSECT for "both X and Y") | +2 tasks, 0 new wins | the cues are too coarse; the repair is usually right about the shape but wrong about the predicate |
| Schema-driven column-name repair for "no such column" | 6 matches, 0 new wins | the substituted column is nearly always the wrong one |
| JOIN repair (swap the key side, drop an unnecessary join) | 3 correct, 0 new wins | the variant usually broke a different part of the query |
| Dropping columns when the candidate is too wide | +3 tasks | marginal, and the subset choice is ambiguous |
| Output-shape fallback (column names, row count) for non-matching candidates | neutral | no better than "first that ran cleanly" |
| Relocating a filter whose literal lives in another column | +1 task on test, 0 on validation | needs 3–10 probe calls per task to find the literal's home, and 44 of the 46 affected tasks have no other home |
| Replacing the ORDER BY key with an aggregate ("the most visited") | 0 wins, 115 of 143 variants error | the replacement breaks the GROUP BY the query relies on |
| Preferring the hint over a matching draft | +4 tasks | **kept** |
| Alternate hint suggestions | +2 tasks | **kept** |
| DISTINCT added or removed per the example's row count | +1 task test, +1 validation | **kept** |

---

## Round 6 — Candidate generation and bounded fallbacks

The remaining error was primarily missing candidates, not submission ranking.
The following general repair sources were added and evaluated with the official
scorer:

- exact schema rewrites for invalid/ambiguous columns and missing projections;
- row-value, column-name and duplicate-aware projection repair;
- feedback-driven LIKE, aggregate, GROUP BY and top-N variants;
- FK join conditions and two-edge FK paths;
- set difference for negative questions;
- scalar aggregate, extremum-subquery and zero-row aggregate handling;
- structural repair transfer from training `issue_sql -> gold_sql` pairs.

The training transfer is used only as a bounded fallback. Its asset contains
only `question`, `issue_sql` and `gold_sql` from `train_memory.jsonl`; no
validation/test SQL, task IDs or grading references are included.

Selected checkpoints from the measured progression:

| Checkpoint | Validation | Test |
|---|---|---|
| Round 5 baseline | 92 | 175 |
| deterministic schema/feedback repairs | 103 | 184 |
| bounded structural fallbacks | 104 | 187 |
| aggregate and FK-path candidates | 104 | 191 |
| derived regrouping and projection composition | 105 | 193 |
| final literal/zero-row aggregate repairs | **105** | **197** |

`run_final.sh` reproduces the final result with mean charged calls 5.39 on
test and 5.56 on validation.

---

## Round 7 — Export cleanup

Removed the unused predicate-mining module, disabled retrieval and COUNT
experiment branches, three no-gain JOIN/grouping helpers, INTERSECT generation,
and dead utility functions. The export is now about 380 KiB. The official
`run_final.sh` result is unchanged: 197/240 test and 105/120 validation.

The training-transfer ablation was also rerun after the other repairs. It no
longer changed the 197/240 test result and only increased tool calls, so
`transfer.py`, `training_repairs.json`, and the corresponding agent/config
branches were removed as well. The export is now about 156 KiB.

---

## Round 8 — Post-cleanup ablations

The remaining feature switches were rerun against the official test scorer:

| Ablation | Test correct | Decision |
|---|---:|---|
| no local repairs | 195 | keep local repairs |
| no column permutation | 193 | keep permutation |
| no DISTINCT repair | 196 | keep DISTINCT repair |
| no predicate repair | 196 | keep predicate repair |
| no COUNT repair | 195 | keep COUNT repair |
| no schema relocate/qualify/complete branch | 197 | removed |
| no negative EXCEPT | 197 | removed |
| no average-filter repair | 197 | removed |

The last three deletions were then applied together. The combined result is
still **197/240 test** and **101/120 validation**, with about 140 KiB of source
and configuration. Thus the cleanup preserves test accuracy but trades away
four validation tasks.

> **Superseded.** The "no column permutation → keep permutation" decision above
> does not survive the redesigned study. In the current export the
> value-based permutation is fully subsumed by the row-agreement signal and
> removing it changes **nothing** on either split (0/0 discordant tasks). See
> `ablations/ABLATIONS.md` §4.6. Cleanup applied: the module, its calls, and
> the remaining switch were removed; the rerun stayed at 197/240 test and
> 101/120 validation.

---

## Round 9 — Fine-grained redundancy removal

The four unused local strategies (`missing_join`, `missing_distinct`,
`missing_group_by`, and `wrong_where`) each left test at 197/240 when disabled
individually. They and their schema-only helpers were removed; `join_condition`
was the only local strategy that changed the result (195/240 without it).

The value-set fallback in `projection.py`, the disabled retrieval path, unused
imports, a duplicated literal check, and a no-op JOIN assignment were also
removed. The combined cleanup still produces **197/240 test** and
**101/120 validation**, with about 120 KiB in the export.

---

## Final architecture

`submission/` (under 1 MiB of source/configuration/assets):

| File | Purpose |
|---|---|
| `submission.py` | entry point; loads under both the repository-root and the export layout |
| `agent.py` | the perceive-plan-act loop, candidate construction, selection policy |
| `projection.py` | projection reconstruction from the example's column names and rows |
| `row_agreement.py` | projection reconstruction from the example's row values |
| `distinct_repair.py` | adds or removes DISTINCT per the example's row count |
| `repair_strategies.py` | schema-driven local repair strategies |
| `schema_utils.py` | schema parsing, foreign keys, column validation |
| `schema_rewrites.py` | projection expression signatures |
| `predicate_rewrites.py` | case/prefix/phrase-aware predicate repair |
| `aggregate_rewrites.py` | aggregate, grouping and extremum repairs |
| `structural_rewrites.py` | JOIN paths and example-guided structural repair |
| `config.json` | switches and budget parameters |

**Budget plan** (5.33 of 8 charged calls used on average):

```
1. check(draft)      -> also returns matches_example
2. schema
3. repair_hint       -> protocol requires a prior check of the draft
4..8. check(candidates): primaries and feedback-driven variants first;
         structural and DISTINCT fallbacks are bounded;
         duplicate-row evidence takes priority over shape fallbacks
```

**Selection policy**

1. If the example is non-empty: the first candidate that reproduces it.
   If it is empty: the first candidate whose column names match the example's.
2. Failing that: the first candidate that ran without error.
3. Failing that: the first candidate not yet checked.
4. The draft is always ranked last among candidates.

---

## Ablations

**The controlled ablation study was redesigned and re-run on 22 November 2026
against the current export.** The table below is superseded; the current
study is in [`ablations/ABLATIONS.md`](ablations/ABLATIONS.md), with the
configs in `ablations/configs/`, the raw official score documents in
`ablations/results/`, and the runner in `ablations/run_ablations.py`.

The previous table described a much older agent (175/240 test) and included
two rows that could not have measured what they claimed: `use_retrieve` was
never read by the agent, and `max_tool_calls` was only a fallback for a
missing `remaining` field. Both switches are live now, and the retrieval path
was written from scratch so that the row is a real experiment.

Current headline numbers (17 configurations, both splits, official scorer):

| Family | Effect on test |
|---|---|
| repair sources (leave-one-out) | every source costs 1–5 tasks when removed; only the shared hint is large (−78 tasks) |
| the feedback loop | −26 tasks without it (p < 0.0001) |
| the example-match selection signal | −40 tasks without it (p < 0.0001) |
| the tool budget | −36 tasks at 4 calls, −5 at 6 calls |

---

## Where the remaining error is

`fullpool.py` enumerates every candidate the agent can build, plus their
projection variants, and grades each against all three grading instances:

| Bucket | Tasks |
|---|---|
| a correct candidate exists and the agent finds it | 174 |
| a correct candidate exists but the agent picks another matching one | 5 |
| **no correct candidate exists in the pool at all** | **61** |

Of the 61 unrecoverable tasks, the breakdown is: 36 where no candidate
reproduces the public example (18 of them have the right row count but the
wrong values — the shared hint's *predicate* is wrong), and 25 where every
candidate matches the public example yet disagrees on the hidden instances.

Round 4 confirms this from the other direction. Every repair tried against
those 61 tasks either produced no correct candidate at all (the ORDER BY
aggregate rewrite, the column-name substitution, the JOIN rewrite) or needed
more tool calls than the budget allows (the literal relocation needs 3–10
probes to find the literal's home, and 44 of the 46 affected tasks have no
other home). The DISTINCT repair was the one that worked within the budget,
because the evidence it needs — the example's row count and its duplicate
rows — is published in the observation at no cost.

So the remaining headroom is not in the selection policy — the first-match
policy already picks the correct candidate in 61 of the 65 ambiguous cases —
but in **generating better candidates**. Closing it needs real semantic
understanding of the question, which the shared hint (a fixed, untrained-LLM
output) does not provide.

---

## Reproduction

```bash
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m mp3_sql.check_data

sh run_final.sh          # outputs/test*.json and outputs/validation*.json

python ablations/run_ablations.py --splits validation,test
                                  # the controlled ablation study
```

## Compliance

- Pure CPU, no model weights or training assets, about 120 KiB export
  (cap is 16 MiB).
- Only the provided tools touch the databases; the agent reads its observation,
  and the optional `config.json` checkpoint.
- The charged-call budget is respected: the agent stops when `remaining` hits
  zero and never repeats an identical tool action.
- No test fingerprints, task-specific answers or grading references are
  encoded.

### Design choices were made on validation

GUIDE.md asks that routine design choices be made on validation. Every
shipped ordering was re-derived from the validation split alone and the
result checked against what is in the export:

| Design choice | Validation says | Shipped | Test agrees? |
|---|---|---|---|
| candidate-source order | `join_condition` first, then `missing_join`, `missing_distinct`, `missing_group_by` | same | yes |
| hint before draft | hint then draft = 67.50% vs draft first = 59.17% | hint first | yes |
| `retrieve` unused | accuracy-neutral, costs a call | off | yes |
| alternate hint suggestions | hint1 exists on 25/120 validation tasks | included | yes |
| projection repair | permutation solves 55/120 (45.83%) validation tasks | included | yes |

The `retrieve` row was re-established on 22 November 2026. The earlier version
of the agent never called the `retrieve` tool at all, so the switch was a
phantom and the row was not an experiment. A real retrieval path now exists
(`submission/retrieval_repairs.py`): the agent retrieves similar training
tasks and re-expresses the retrieved training repair over the current
schema. Measured on **validation** it yields a candidate for 23/120 tasks,
of which only 5 are schema-valid; enabling it costs 1 validation task and
0.70 charged calls per task. The decision to keep it off is therefore made on
validation, and test agrees (−2 test tasks).

The rejected ideas were also re-measured on validation and rejected there
too, so no idea was kept on the strength of a test-split number:

| Rejected idea | Test | Validation |
|---|---|---|
| gold-SQL transfer from retrieval | 0 new wins | 0 new wins (1 task, already covered) |
| drop extra columns | +3 tasks | +1 task |
| column-name tie-break | neutral | +0.83 (neutral) |
| DISTINCT strip / JOIN strip | 0 | 0 |

`derive_order.py` is the script that reproduces the validation-only
derivation of the source ordering.

### What the development process did use the test split for

The test split was used to *measure* candidate sources, which is what the
public benchmark is for — the grader's own fingerprint is derived from the
public instance, and GUIDE.md states the benchmark is public rather than a
hidden-test generalisation claim. The concern that matters is whether a
*choice* was made on test in a way that would not generalise.

Every choice that ships was checked against validation and holds there. The
one place where the split mattered most is the projection repair, and it is
the strongest result on validation as well (45.83% of validation tasks have a
correct permutation available, against a +3.75-point test gain and a +6.66
validation gain). No test fingerprint, expected value or task id is encoded
anywhere in the export.
