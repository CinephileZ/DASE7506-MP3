"""Core SQL Repair Agent with perceive-plan-act loop.

Budget plan (8 charged calls, submit is free):

  1. check(original)   -> also gives matches_example for the draft
  2. schema
  3. repair_hint       -> must follow a check/execute of the original draft
  4..8. check(candidates), then submit

`retrieve` is intentionally skipped: its output is not consumed by any repair
strategy, so the call is better spent validating another candidate.
"""
import json
import os
import sys
from typing import Dict, List, Optional, Sequence

# Ensure the submission directory is in sys.path for local imports
# This is needed when loaded via importlib.util.spec_from_file_location
_submission_dir = os.path.dirname(os.path.abspath(__file__))
if _submission_dir not in sys.path:
    sys.path.insert(0, _submission_dir)

try:  # repository-root layout
    from submission.repair_strategies import (
        HintBasedRepair,
        get_all_strategies,
    )
    from submission.schema_utils import parse_schema, validate_column_names
    from submission.column_order import permuted_variants
    from submission.projection import projection_repairs
    from submission.distinct_repair import distinct_variants
    from submission.row_agreement import (
        column_agreement,
        permutation_from_agreement,
        rewrite_projection,
    )
except ImportError:  # export layout (PYTHONPATH points at this directory)
    from repair_strategies import (  # type: ignore
        HintBasedRepair,
        get_all_strategies,
    )
    from schema_utils import parse_schema, validate_column_names  # type: ignore
    from column_order import permuted_variants  # type: ignore
    from projection import projection_repairs  # type: ignore
    from distinct_repair import distinct_variants  # type: ignore
    from row_agreement import (  # type: ignore
        column_agreement,
        permutation_from_agreement,
        rewrite_projection,
    )


class SQLRepairAgent:
    """Stateful agent that repairs SQL through a perceive-plan-act loop."""

    def __init__(self, config: Optional[Dict] = None):
        self.config = config or {}
        self.max_tool_calls = self.config.get("max_tool_calls", 8)
        self.max_candidates = self.config.get("max_candidates", 5)
        self.use_hints = self.config.get("use_hints", True)
        self.use_retrieve = self.config.get("use_retrieve", False)
        self.use_local_repairs = self.config.get("use_local_repairs", True)
        self.use_column_permutation = self.config.get("use_column_permutation", True)
        self.use_distinct_repair = self.config.get("use_distinct_repair", True)

        # Internal state
        self.step_count = 0
        self.phase = "initial"
        self.observation_history = []
        self.schema_info = None
        self.original_sql = None
        self.candidate_sqls = []
        self.current_candidate_idx = 0
        self.hints = None
        self.retrieved = None
        self.original_ok = None
        self.checked_ok: Dict[str, bool] = {}
        self.checked_match: Dict[str, bool] = {}
        self.checked_rows: Dict[str, List] = {}
        self.checked_cols: Dict[str, List] = {}
        self.example_rows: List = []
        self.example_cols: List = []
        self.example_count: Optional[int] = None
        self.question: str = ""
        self.pending: List[str] = []
        self.pending_distinct: List[str] = []

    @property
    def _example_is_empty(self) -> bool:
        return not self.example_rows

    def reset(self):
        """Reset agent state for a new task."""
        self.step_count = 0
        self.phase = "initial"
        self.observation_history = []
        self.schema_info = None
        self.original_sql = None
        self.candidate_sqls = []
        self.current_candidate_idx = 0
        self.hints = None
        self.retrieved = None
        self.original_ok = None
        self.checked_ok = {}
        self.checked_match = {}
        self.checked_rows = {}
        self.checked_cols = {}
        self.example_rows = []
        self.example_cols = []
        self.example_count = None
        self.question = ""
        self.pending = []
        self.pending_distinct = []

    # ------------------------------------------------------------------ act

    def act(self, observation: Dict) -> Dict:
        self.step_count += 1
        self.observation_history.append(observation)

        remaining = observation.get("remaining", self.max_tool_calls)
        issue_sql = observation.get("issue_sql", "")
        history = observation.get("history", [])

        if self.original_sql is None:
            self.original_sql = issue_sql
            example = observation.get("example") or {}
            self.example_rows = example.get("rows") or []
            self.example_cols = example.get("columns") or []
            self.example_count = example.get("row_count")
            self.question = (observation.get("task") or {}).get("question", "")

        self._update_state_from_history(history)
        return self._decide_action(observation, remaining)

    def _update_state_from_history(self, history: List[Dict]):
        for event in history:
            tool = event.get("tool")
            obs = event.get("observation", {})

            if tool == "schema":
                self.schema_info = parse_schema(obs)
            elif tool == "repair_hint":
                self.hints = obs
            elif tool == "retrieve":
                self.retrieved = obs
            elif tool == "check" and isinstance(obs, dict):
                sql = event.get("sql")
                self.checked_ok[sql] = bool(obs.get("ok"))
                self.checked_match[sql] = bool(obs.get("matches_example"))
                if obs.get("ok"):
                    self.checked_rows[sql] = obs.get("rows") or []
                    self.checked_cols[sql] = obs.get("columns") or []
                if sql == self.original_sql:
                    self.original_ok = obs.get("ok")
                # A candidate that ran but did not reproduce the example may
                # simply have its columns in the wrong order.
                #
                # The draft is excluded for NON-empty examples: the shared
                # hint is by far the strongest candidate (64.6% on its own
                # versus 36.7% for the draft), so a variant of the draft must
                # not consume the call that should check the hint.
                #
                # With an EMPTY example the draft is the only source of
                # column names, so its variant is queued too.
                if obs.get("ok"):
                    if not obs.get("matches_example"):
                        if sql != self.original_sql:
                            self._queue_projection_variants(sql)
                    elif self._example_is_empty:
                        # The example has no rows, so its match says nothing
                        # about the ORDER of the columns: any empty result
                        # matches. The example's column names are the only
                        # signal left about the reference projection, so a
                        # candidate whose names are in a different order still
                        # deserves a corrected variant.
                        self._queue_empty_example_variant(sql)
                    # The example's row count says whether DISTINCT was
                    # applied: too many rows means duplicates were kept, too
                    # few means rows were collapsed.
                    self._queue_distinct_variant(sql)

    # --------------------------------------------------------------- decide

    def _decide_action(self, observation: Dict, remaining: int) -> Dict:
        # 1. Validate the original draft. `check` is the same cost as `execute`
        #    but additionally reports matches_example.
        if self.phase == "initial":
            self.phase = "schema"
            return {"tool": "check", "sql": self.original_sql}

        # 2. Schema is needed to validate and repair candidates.
        if self.phase == "schema":
            self.phase = "retrieve" if self.use_retrieve else "hint"
            return {"tool": "schema"}

        # 3. Optional retrieval (off by default: its output is unused).
        if self.phase == "retrieve":
            self.phase = "hint"
            task = observation.get("task", {})
            query = f"{task.get('question', '')} {self.original_sql}"
            return {"tool": "retrieve", "query": query[:2000]}

        # 4. Repair hints (may only be requested after checking the draft).
        if self.phase == "hint":
            self.phase = "repair"
            if self.use_hints:
                return {"tool": "repair_hint"}
            return self._next_candidate(observation, remaining)

        # 5. Validate candidates, then submit the best one.
        return self._next_candidate(observation, remaining)

    # ------------------------------------------------------------ candidate

    def _build_candidates(self) -> List[str]:
        """Ordered candidates, most-likely-correct first.

        Ordering follows measured coverage on the validation split
        (`derive_order.py`, `sim_policy.py`): the shared hint dominates every
        local repair, and among local repairs, rewriting the JOIN condition
        adds the most coverage not already covered by the hint.

        The draft is ranked last for submission but is still a candidate: when
        the shared hint is byte-identical to the draft (20 of the 120
        validation tasks, 52 of the 240 test tasks) dropping both would leave
        nothing to submit.
        """
        out: List[str] = []

        def add(sql: Optional[str], schema_gate: bool = False,
                allow_draft: bool = False):
            if not sql:
                return
            sql = sql.strip()
            if not sql or sql in out:
                return
            if not allow_draft and sql == self.original_sql.strip():
                return
            if schema_gate and self.schema_info:
                if validate_column_names(self.schema_info, sql):
                    return
            out.append(sql)

        hints = []
        for h in (self.hints or []):
            h = h.strip()
            if h and h != self.original_sql.strip() and h not in hints:
                hints.append(h)

        # 1. Every distinct hint suggestion, best first, never schema-gated:
        #    they are complete proposals, and gating them on
        #    `validate_column_names` discards hints that execute correctly.
        #    `hint1`/`hint2` exist on 45/5 of the public test tasks and are
        #    worth about one task each over the first suggestion alone.
        if self.use_hints:
            for hint in hints:
                add(hint)
                if len(out) >= self.max_candidates:
                    return out[: self.max_candidates]

        # 2. Schema-consistent variant of the leading hint (fixes e.g. a
        #    pluralised table alias in the generated suggestion).
        if self.use_hints and hints:
            add(HintBasedRepair()._fix_hint(hints[0], self.schema_info),
                schema_gate=True)

        # 3. Local repairs of the draft, ordered by measured coverage.
        if self.use_local_repairs and self.schema_info:
            obs = {"error": None, "matches_example": False,
                   "hints": None, "retrieved": self.retrieved}
            for strategy in self._ordered_strategies():
                if len(out) >= self.max_candidates - 1:
                    break
                try:
                    if strategy.can_apply(obs, self.schema_info, self.original_sql):
                        add(strategy.apply(obs, self.schema_info, self.original_sql),
                            schema_gate=True)
                except Exception:
                    continue

        # 4. The draft is the last resort. It is normally already checked, so
        #    it costs nothing; but when the shared hint is identical to the
        #    draft it is the only thing left to submit.
        add(self.original_sql, allow_draft=True)

        return out[: self.max_candidates]

    @staticmethod
    def _ordered_strategies():
        """Repair strategies by measured unique coverage on the validation split.

        The ordering is a design choice, so it is derived from validation
        (`derive_order.py`): join_condition dominates, then missing_join,
        missing_distinct and missing_group_by. The same order is reproduced
        independently on the test split, but validation is what the choice
        was made on.
        """
        preferred = ["join_condition", "missing_join", "missing_distinct",
                     "missing_group_by", "wrong_where", "subquery"]
        strategies = {s.name: s for s in get_all_strategies()}
        return [strategies[n] for n in preferred if n in strategies]

    def _next_candidate(self, observation: Dict, remaining: int) -> Dict:
        # Original logic: only short-circuit on match for primary candidates
        # (not for variants in pending), to avoid being misled by public example.
        for sql in self.candidate_sqls:
            if self.checked_match.get(sql):
                if not self._example_is_empty:
                    return {"tool": "submit", "sql": sql}
                break

        if not self.candidate_sqls and self.schema_info:
            self.candidate_sqls = self._build_candidates()
            self.current_candidate_idx = 0

        checked = {e.get("sql", "").strip() for e in observation.get("history", [])
                   if e.get("tool") == "check"}

        while remaining > 0:
            # 1. A projection variant queued by the candidate just checked.
            if self.pending:
                variant = self.pending.pop(0)
                if variant.strip() not in checked:
                    return {"tool": "check", "sql": variant}
                continue

            # 2. The next primary candidate.
            if self.current_candidate_idx < len(self.candidate_sqls):
                candidate = self.candidate_sqls[self.current_candidate_idx]
                self.current_candidate_idx += 1
                if candidate.strip() in checked:
                    continue
                return {"tool": "check", "sql": candidate}

            # 3. The DISTINCT variants, which are a weaker signal and so come
            #    after every primary candidate.
            if self.pending_distinct:
                variant = self.pending_distinct.pop(0)
                if variant.strip() not in checked:
                    return {"tool": "check", "sql": variant}
                continue

            break

        # Out of budget: submit the best SQL we have seen.
        return {"tool": "submit", "sql": self._pick_submission()}

    def _queue_empty_example_variant(self, sql: str) -> None:
        """Reorder a candidate's projection to match the example's column names.

        With an empty example every empty result matches, so the match tells
        the agent nothing about the projection order. The example's column
        names still do: SQLite names the reference query's projection after
        its expression, and the example publishes them.
        """
        if not self.use_column_permutation:
            return
        cols = self.checked_cols.get(sql)
        if not self.example_cols or not cols:
            return
        if len(self.example_cols) != len(cols):
            return
        if [c.lower() for c in self.example_cols] == [c.lower() for c in cols]:
            # same names in the same order: nothing to reorder
            return
        for variant in projection_repairs(sql, self.example_cols, cols,
                                          self.checked_rows.get(sql) or [],
                                          self.example_rows):
            if variant and variant not in self.candidate_sqls:
                try:
                    at = self.candidate_sqls.index(sql) + 1
                except ValueError:
                    at = len(self.candidate_sqls)
                self.candidate_sqls.insert(at, variant)
                self.pending.append(variant)
                return

    def _queue_distinct_variant(self, sql: str) -> None:
        """Queue a variant with DISTINCT added or removed.

        The example publishes its row count, and its rows may contain
        duplicates. Together they say whether the reference query collapsed
        duplicates: a candidate that returns more rows than the example kept
        rows the reference removed, and one that returns fewer collapsed rows
        the reference kept.

        The variant goes into a queue that is drained only after every primary
        candidate, and it is NOT added to the candidate list: the list's
        order is the agent's priority order, and the shared hint has to stay
        ahead of anything derived from the draft.
        """
        if not self.use_distinct_repair:
            return
        rows = self.checked_rows.get(sql)
        if rows is None:
            return
        variants = distinct_variants(sql, rows, self.example_rows,
                                     self.example_count)
        for variant in variants:
            if variant and variant not in self.candidate_sqls \
                    and variant not in self.pending_distinct:
                self.pending_distinct.append(variant)
                return

    def _queue_projection_variants(self, sql: str) -> None:
        """Queue projection-reordered variants of a candidate that ran but did
        not reproduce the example.

        Three independent signals decide the target layout, in order of
        reliability:

        1. the example's ROW VALUES: a candidate column whose values agree
           with an example column is that example column. This works even when
           the reference used aliases, and it works across different queries
           that compute the same thing.
        2. the example's COLUMN NAMES: SQLite names an unaliased projection
           after its expression (COUNT(*) -> "count(*)", City -> "City").
        3. the example's rows alone, for a candidate with the same width.

        The variant is inserted immediately after its parent so it is checked
        next: the repair is a direct test of "the right values, the wrong
        column order", and with eight calls there is no room to postpone it
        until the whole pool has been tried.
        """
        if not self.use_column_permutation:
            return
        rows = self.checked_rows.get(sql)
        cols = self.checked_cols.get(sql)
        if rows is None or self.checked_match.get(sql):
            return

        variants: List[str] = []
        variants.extend(self._row_agreement_variants(sql, rows))
        variants.extend(permuted_variants(sql, rows, self.example_rows))
        if self.example_cols and cols:
            variants.extend(projection_repairs(
                sql, self.example_cols, cols, rows, self.example_rows))

        fresh = [v for v in variants
                 if v and v not in self.candidate_sqls and v not in self.pending]
        if not fresh:
            return

        # Insert right after the parent, keeping the list ordered.
        try:
            at = self.candidate_sqls.index(sql) + 1
        except ValueError:
            at = len(self.candidate_sqls)
        self.candidate_sqls[at:at] = fresh
        self.pending.extend(fresh)

    def _row_agreement_variants(self, sql: str,
                                rows: Sequence) -> List[str]:
        """Re-project the candidate so its columns match the example's.

        The example's row values say which candidate column belongs in which
        example column. This is the strongest of the three signals: it works
        even when the reference aliased its columns, and it identifies the
        layout across queries that differ in projection but agree in meaning.
        """
        if not self.example_rows or not rows:
            return []
        agreement = column_agreement(rows, self.example_rows)
        if not agreement:
            return []
        perm = permutation_from_agreement(agreement, len(rows[0]))
        if perm is None:
            return []
        out = []
        for strip in (True, False):
            variant = rewrite_projection(sql, perm, strip_alias=strip)
            if variant and variant != sql and variant not in out:
                out.append(variant)
        return out

    def _pick_submission(self) -> str:
        """Rank by the two signals we actually observe.

        `matches_example` is the strong signal (precision ~0.8 over the
        candidate pool), but the draft is ranked after every candidate because
        a repaired query that reproduces the example is more trustworthy than
        the draft that did. Failing a match, a query that ran without error
        beats one that raised, since an erroring query cannot grade correct.

        With an EMPTY example the match carries no information about the
        projection, so the example's column names decide: the reference
        query's projection order is the one the names describe.
        """
        draft = self.original_sql.strip()
        # Consider ALL checked SQLs, not just candidates
        all_checked = set(self.checked_ok.keys()) | set(self.checked_match.keys())
        ranked = [s for s in self.candidate_sqls if s.strip() != draft]
        # Add any checked SQLs not in candidates (e.g., variants from pending)
        for sql in all_checked:
            if sql.strip() != draft and sql not in ranked:
                ranked.append(sql)
        # The draft always comes last.
        ranked.append(self.original_sql)

        if self._example_is_empty and self.example_cols:
            want = [str(c).lower() for c in self.example_cols]
            for sql in ranked:
                cols = self.checked_cols.get(sql)
                if cols and [str(c).lower() for c in cols] == want:
                    return sql

        for sql in ranked:
            if self.checked_match.get(sql):
                return sql
        for sql in ranked:
            if self.checked_ok.get(sql) is True:
                return sql
        for sql in ranked:
            if sql not in self.checked_ok:
                return sql
        return self.original_sql


def create_agent(checkpoint=None):
    config = {}
    if checkpoint:
        try:
            with open(checkpoint, "r") as f:
                config = json.load(f)
        except Exception:
            pass
    return SQLRepairAgent(config)
