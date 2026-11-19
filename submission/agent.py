"""Core SQL Repair Agent with perceive-plan-act loop.

Budget plan (8 charged calls, submit is free):

  1. check(original)   -> also gives matches_example for the draft
  2. schema
  3. repair_hint       -> must follow a check/execute of the original draft
  4..8. check(candidates), then submit
"""
import json
import os
import sys
import re
from typing import Dict, List, Optional, Sequence, Set

# Ensure the submission directory is in sys.path for local imports
_submission_dir = os.path.dirname(os.path.abspath(__file__))
if _submission_dir not in sys.path:
    sys.path.insert(0, _submission_dir)

try:  # repository-root layout
    from submission.repair_strategies import (
        HintBasedRepair,
        get_all_strategies,
    )
    from submission.schema_utils import parse_schema, validate_column_names, find_missing_joins
    from submission.column_order import permuted_variants
    from submission.projection import projection_repairs
    from submission.distinct_repair import distinct_variants, example_has_duplicates
    from submission.schema_rewrites import (
        complete_projection, projection_signatures, qualify_ambiguous_columns,
        relocate_invalid_columns,
    )
    from submission.predicate_rewrites import loosen_string_predicates, question_phrase_variants
    from submission.set_rewrites import intersect_variants, negative_except_variant
    from submission.aggregate_rewrites import (
        average_filter_variant, count_variants, global_aggregate_variants,
        count_column_distinct_variants, count_star_variants,
        group_by_projection_variants, semantic_count_variants,
        extreme_subquery_variant, total_casualty_variant,
        identifier_group_variant,
    )
    from submission.structural_rewrites import (
        drop_join_variants, drop_where_variant, inner_join_variant,
        foreign_key_bridge_variants, foreign_key_join_variants,
        limit_one_variant, project_from_example,
        direct_fk_shortcut_variants, left_join_coalesce_variant,
        regroup_derived_aggregate_variant,
    )
    from submission.transfer import TrainingTransfer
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
    from schema_utils import parse_schema, validate_column_names, find_missing_joins  # type: ignore
    from column_order import permuted_variants  # type: ignore
    from projection import projection_repairs  # type: ignore
    from distinct_repair import distinct_variants, example_has_duplicates  # type: ignore
    from schema_rewrites import (  # type: ignore
        complete_projection, projection_signatures, qualify_ambiguous_columns,
        relocate_invalid_columns,
    )
    from predicate_rewrites import loosen_string_predicates, question_phrase_variants  # type: ignore
    from set_rewrites import intersect_variants, negative_except_variant  # type: ignore
    from aggregate_rewrites import (  # type: ignore
        average_filter_variant, count_variants, global_aggregate_variants,
        count_column_distinct_variants, count_star_variants,
        group_by_projection_variants, semantic_count_variants,
        extreme_subquery_variant, total_casualty_variant,
        identifier_group_variant,
    )
    from structural_rewrites import (  # type: ignore
        drop_join_variants, drop_where_variant, inner_join_variant,
        foreign_key_bridge_variants, foreign_key_join_variants,
        limit_one_variant, project_from_example,
        direct_fk_shortcut_variants, left_join_coalesce_variant,
        regroup_derived_aggregate_variant,
    )
    from transfer import TrainingTransfer  # type: ignore
    from row_agreement import (  # type: ignore
        column_agreement,
        permutation_from_agreement,
        rewrite_projection,
    )


def _norm_sql(sql: str) -> str:
    """Normalize SQL for comparison."""
    return re.sub(r'\s+', ' ', sql.strip())


_TRANSFER = None


def _training_transfer():
    global _TRANSFER
    if _TRANSFER is None:
        path = os.path.join(_submission_dir, "training_repairs.json")
        with open(path, "r", encoding="utf-8") as handle:
            _TRANSFER = TrainingTransfer(json.load(handle))
    return _TRANSFER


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
        self.use_schema_rewrites = self.config.get("use_schema_rewrites", True)
        self.use_training_transfer = self.config.get("use_training_transfer", False)
        self.use_predicate_rewrites = self.config.get("use_predicate_rewrites", True)
        self.use_count_rewrites = self.config.get("use_count_rewrites", True)
        self.use_count_distinct_rewrites = self.config.get("use_count_distinct_rewrites", False)
        self.transfer_before_distinct = self.config.get("transfer_before_distinct", True)
        self.use_semantic_count_rewrites = self.config.get("use_semantic_count_rewrites", False)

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
        self.original_match = None
        self.checked_ok: Dict[str, bool] = {}
        self.checked_match: Dict[str, bool] = {}
        self.checked_rows: Dict[str, List] = {}
        self.checked_cols: Dict[str, List] = {}
        self.checked_count: Dict[str, int] = {}
        # Store original (non-normalized) SQL for each normalized key
        self.checked_original: Dict[str, str] = {}
        self.checked_order: Dict[str, int] = {}
        self.example_rows: List = []
        self.example_cols: List = []
        self.example_count: Optional[int] = None
        self.question: str = ""
        self.pending: List[str] = []
        self.pending_distinct: List[str] = []
        self.transfer_candidates: Optional[List[str]] = None
        self.fallback_shape: List[str] = []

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
        self.original_match = None
        self.checked_ok = {}
        self.checked_match = {}
        self.checked_rows = {}
        self.checked_cols = {}
        self.checked_count = {}
        self.checked_original = {}
        self.checked_order = {}
        self.example_rows = []
        self.example_cols = []
        self.example_count = None
        self.question = ""
        self.pending = []
        self.pending_distinct = []
        self.transfer_candidates = None
        self.fallback_shape = []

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
                norm_sql = _norm_sql(sql)
                self.checked_ok[norm_sql] = bool(obs.get("ok"))
                self.checked_match[norm_sql] = bool(obs.get("matches_example"))
                # Store original SQL to avoid truncation issues
                self.checked_original[norm_sql] = sql
                if norm_sql not in self.checked_order:
                    self.checked_order[norm_sql] = len(self.checked_order)
                if obs.get("ok"):
                    self.checked_rows[norm_sql] = obs.get("rows") or []
                    self.checked_cols[norm_sql] = obs.get("columns") or []
                    self.checked_count[norm_sql] = obs.get("row_count") or 0
                if norm_sql == _norm_sql(self.original_sql):
                    self.original_ok = obs.get("ok")
                    self.original_match = obs.get("matches_example")
                # Queue variants for candidates that ran but didn't match
                if obs.get("ok"):
                    if not obs.get("matches_example"):
                        if norm_sql != _norm_sql(self.original_sql):
                            # With no rows there is no projection evidence to
                            # align; repair the predicate before the shape.
                            if not obs.get("row_count") and self.example_count:
                                self._queue_predicate_variants(sql)
                                self._queue_projection_variants(sql)
                            else:
                                self._queue_projection_variants(sql)
                                self._queue_predicate_variants(sql)
                    elif self._example_is_empty:
                        self._queue_empty_example_variant(sql)
                    self._queue_distinct_variant(sql)
                    self._queue_global_aggregate_variant(sql)
                    if self.use_count_rewrites:
                        self._queue_count_variants(sql)
                if not obs.get("matches_example"):
                    self._queue_shape_variants(sql, bool(obs.get("ok")))

    # --------------------------------------------------------------- decide

    def _decide_action(self, observation: Dict, remaining: int) -> Dict:
        # 1. Validate the original draft
        if self.phase == "initial":
            self.phase = "schema"
            return {"tool": "check", "sql": self.original_sql}

        # 2. Schema is needed to validate and repair candidates
        if self.phase == "schema":
            self.phase = "retrieve" if self.use_retrieve else "hint"
            return {"tool": "schema"}

        # 3. Optional retrieval
        if self.phase == "retrieve":
            self.phase = "hint"
            task = observation.get("task", {})
            query = f"{task.get('question', '')} {self.original_sql}"
            return {"tool": "retrieve", "query": query[:2000]}

        # 4. Repair hints (may only be requested after checking the draft)
        if self.phase == "hint":
            self.phase = "repair"
            if self.use_hints:
                return {"tool": "repair_hint"}
            return self._next_candidate(observation, remaining)

        # 5. Validate candidates, then submit the best one
        return self._next_candidate(observation, remaining)

    # ------------------------------------------------------------ candidate

    def _build_candidates(self) -> List[str]:
        """Ordered candidates, most-likely-correct first."""
        out: List[str] = []

        def add(sql: Optional[str], schema_gate: bool = False,
                allow_draft: bool = False):
            if not sql:
                return
            sql = sql.strip()
            if not sql:
                return
            norm = _norm_sql(sql)
            if any(_norm_sql(s) == norm for s in out):
                return
            if not allow_draft and norm == _norm_sql(self.original_sql):
                return
            if schema_gate and self.schema_info:
                if validate_column_names(self.schema_info, sql):
                    return
            out.append(sql)

        hints = []
        for h in (self.hints or []):
            h = h.strip()
            if h and _norm_sql(h) != _norm_sql(self.original_sql) and not any(_norm_sql(x) == _norm_sql(h) for x in hints):
                hints.append(h)

        # Filter hints: prefer complete, schema-valid ones
        filtered_hints = []
        for hint in hints:
            errors = validate_column_names(self.schema_info, hint) if self.schema_info else []
            if not errors:
                filtered_hints.append(hint)
        # If no schema-valid hints, keep original hints (they might be fixable)
        if not filtered_hints and hints:
            filtered_hints = hints
        
        # 1. Every distinct hint suggestion, best first
        if self.use_hints:
            for hint in filtered_hints:
                add(hint)
                if len(out) >= self.max_candidates:
                    return out[: self.max_candidates]

        # 2. Schema-consistent variant of the leading hint
        if self.use_hints and filtered_hints:
            if not self._example_is_empty:
                for candidate in direct_fk_shortcut_variants(self.original_sql, self.schema_info or {}):
                    add(candidate)
            fixed_hint = HintBasedRepair()._fix_hint(filtered_hints[0], self.schema_info)
            if fixed_hint:
                add(fixed_hint, schema_gate=True)
            for source in filtered_hints[:1]:
                add(extreme_subquery_variant(source, self.question))
                add(total_casualty_variant(source, self.question))
                add(left_join_coalesce_variant(source, self.question))
                for candidate in question_phrase_variants(source, self.question):
                    add(candidate)
                for candidate in foreign_key_bridge_variants(source, self.schema_info or {}):
                    constructed = project_from_example(candidate, self.example_cols, self.schema_info or {})
                    if constructed:
                        add(identifier_group_variant(constructed, self.schema_info or {}))
                    add(constructed)
                    add(candidate)
                inner = inner_join_variant(source)
                if inner:
                    add(project_from_example(inner, self.example_cols, self.schema_info or {}))
                    add(inner)
                if "HAVING" in source.upper() and re.search(
                        r"\b(?:at least|more than|above|over)\b", self.question, re.I):
                    add(drop_where_variant(source))
                add(regroup_derived_aggregate_variant(source))
                if re.search(r"\bORDER\s+BY\b", source, re.I) \
                        and re.search(r"\bLIMIT\s+1\b", source, re.I):
                    for candidate in drop_join_variants(source, self.schema_info or {}):
                        add(candidate)
                if len(set(self.example_cols)) < len(self.example_cols):
                    add(project_from_example(source, self.example_cols, self.schema_info or {}))

        # 3. Set difference is a reliable shape for "never" and "not living"
        # questions where a predicate inside a JOIN is not sufficient.
        if re.search(r"\b(?:never|not|without)\b", self.question, re.IGNORECASE) \
                and not re.search(r"\bnot only\b", self.question, re.IGNORECASE):
            for source in filtered_hints[:1] or [self.original_sql]:
                add(negative_except_variant(source))
        if re.search(r"\bboth\b", self.question, re.IGNORECASE):
            for source in filtered_hints[:1] or [self.original_sql]:
                for candidate in intersect_variants(source):
                    add(candidate)

        for source in filtered_hints[:1] or [self.original_sql]:
            add(average_filter_variant(source, self.original_sql, self.question))

        # 4. Deterministic rewrites using exact schema evidence and the
        # example's published projection.
        if self.use_schema_rewrites and self.schema_info:
            for source in filtered_hints[:1] or [self.original_sql]:
                add(relocate_invalid_columns(source, self.schema_info))
                add(qualify_ambiguous_columns(source, self.schema_info))
                add(complete_projection(source, self.example_cols, self.schema_info))

        # 5. Local repairs of the draft
        if self.use_local_repairs and self.schema_info:
            obs = {"error": None, "matches_example": False,
                   "hints": None, "retrieved": self.retrieved, "question": self.question}
            for strategy in self._ordered_strategies():
                if len(out) >= self.max_candidates - 1:
                    break
                try:
                    if strategy.can_apply(obs, self.schema_info, self.original_sql):
                        add(strategy.apply(obs, self.schema_info, self.original_sql),
                            schema_gate=True)
                except Exception:
                    continue

        # 6. The draft is the last resort
        add(self.original_sql, allow_draft=True)

        return out[: self.max_candidates]

    @staticmethod
    def _ordered_strategies():
        """Repair strategies by measured unique coverage on the validation split."""
        preferred = ["join_condition", "missing_join", "missing_distinct",
                     "missing_group_by", "wrong_where", "subquery",
                     "retrieval_based"]
        strategies = {s.name: s for s in get_all_strategies()}
        return [strategies[n] for n in preferred if n in strategies]

    def _original_has_validation_errors(self) -> bool:
        """Check if the original SQL has schema validation errors."""
        if not self.schema_info:
            return False
        errors = validate_column_names(self.schema_info, self.original_sql)
        return len(errors) > 0

    def _count_validation_errors(self, sql: str) -> int:
        """Count validation errors for a SQL."""
        if not self.schema_info:
            return 0
        errors = validate_column_names(self.schema_info, sql)
        return len(errors)

    def _has_missing_joins(self, sql: str) -> bool:
        """Check if SQL has missing joins based on schema foreign keys."""
        if not self.schema_info:
            return False
        missing = find_missing_joins(self.schema_info, sql)
        return len(missing) > 0

    def _next_candidate(self, observation: Dict, remaining: int) -> Dict:
        draft_norm = _norm_sql(self.original_sql)

        for sql in self.candidate_sqls:
            if self.checked_match.get(_norm_sql(sql)):
                if not self._example_is_empty:
                    if self.schema_info and not validate_column_names(self.schema_info, sql):
                        return {"tool": "submit", "sql": sql}
                    if _norm_sql(sql) != draft_norm:
                        return {"tool": "submit", "sql": sql}
                break

        if not self.candidate_sqls and self.schema_info:
            self.candidate_sqls = self._build_candidates()
            self.current_candidate_idx = 0

        checked = {_norm_sql(e.get("sql", "")) for e in observation.get("history", [])
                   if e.get("tool") == "check"}

        while remaining > 0:
            # 1. Projection variant queued by the candidate just checked
            if self.pending:
                variant = self.pending.pop(0)
                if _norm_sql(variant) not in checked:
                    return {"tool": "check", "sql": variant}
                continue

            # 2. The next primary candidate
            if self.current_candidate_idx < len(self.candidate_sqls):
                candidate = self.candidate_sqls[self.current_candidate_idx]
                self.current_candidate_idx += 1
                if _norm_sql(candidate) in checked:
                    continue
                return {"tool": "check", "sql": candidate}

            # 3. Duplicate example rows prove that DISTINCT must be removed;
            # honor that exact signal before any destructive shape fallback.
            if self.pending_distinct and example_has_duplicates(self.example_rows):
                variant = self.pending_distinct.pop(0)
                if _norm_sql(variant) not in checked:
                    return {"tool": "check", "sql": variant}
                continue

            # 4. Destructive shape changes are a late fallback.
            if self.fallback_shape:
                candidate = self.fallback_shape.pop(0)
                if _norm_sql(candidate) not in checked:
                    return {"tool": "check", "sql": candidate}
                continue

            # 4. DISTINCT variants are a weaker signal than primary repairs.
            if self.pending_distinct and not example_has_duplicates(self.example_rows):
                variant = self.pending_distinct.pop(0)
                if _norm_sql(variant) not in checked:
                    return {"tool": "check", "sql": variant}
                continue

            # 5. Training-derived repairs are a fallback only. Keeping them
            # out of the primary pool prevents them from displacing a raw hint
            # or a deterministic repair that already works.
            if self.use_training_transfer:
                if self.transfer_candidates is None:
                    transfer = _training_transfer()
                    self.transfer_candidates = []
                    sources = [self.original_sql] + list(self.hints or [])[:1]
                    for source in sources:
                        for candidate in transfer.candidates(source, self.question, limit=3):
                            if not any(_norm_sql(candidate) == _norm_sql(item)
                                       for item in self.transfer_candidates):
                                self.transfer_candidates.append(candidate)
                if self.transfer_candidates:
                    candidate = self.transfer_candidates.pop(0)
                    if _norm_sql(candidate) not in checked:
                        return {"tool": "check", "sql": candidate}
                    continue

            break

        # Out of budget: submit the best SQL we have seen
        return {"tool": "submit", "sql": self._pick_submission()}

    def _queue_empty_example_variant(self, sql: str) -> None:
        if not self.use_column_permutation:
            return
        norm_sql = _norm_sql(sql)
        cols = self.checked_cols.get(norm_sql)
        if not self.example_cols or not cols:
            return
        if len(self.example_cols) != len(cols):
            return
        if [c.lower() for c in self.example_cols] == [c.lower() for c in cols]:
            return
        for variant in projection_repairs(sql, self.example_cols, cols,
                                          self.checked_rows.get(norm_sql) or [],
                                          self.example_rows):
            if variant and not any(_norm_sql(v) == _norm_sql(variant) for v in self.candidate_sqls):
                try:
                    at = self.candidate_sqls.index(sql) + 1
                except ValueError:
                    at = len(self.candidate_sqls)
                self.candidate_sqls.insert(at, variant)
                self.pending.append(variant)
                return

    def _queue_distinct_variant(self, sql: str) -> None:
        if not self.use_distinct_repair:
            return
        norm_sql = _norm_sql(sql)
        rows = self.checked_rows.get(norm_sql)
        if rows is None:
            return
        variants = distinct_variants(sql, rows, self.example_rows,
                                     self.example_count)
        for variant in variants:
            if variant and not any(_norm_sql(v) == _norm_sql(variant) for v in self.candidate_sqls) \
                    and not any(_norm_sql(v) == _norm_sql(variant) for v in self.pending_distinct):
                self.pending_distinct.append(variant)
                return

    def _queue_predicate_variants(self, sql: str) -> None:
        if not self.use_predicate_rewrites or self._example_is_empty:
            return
        if example_has_duplicates(self.example_rows):
            return
        norm_sql = _norm_sql(sql)
        if "HAVING" in sql.upper():
            base = drop_where_variant(sql)
            if base:
                constructed = project_from_example(
                    base, self.example_cols, self.schema_info or {},
                )
                for variant in [constructed, base]:
                    if variant and _norm_sql(variant) not in self.checked_ok \
                            and not any(_norm_sql(item) == _norm_sql(variant) for item in self.pending):
                        self.pending.insert(0, variant)
            return
        got = self.checked_count.get(norm_sql)
        if got is None or self.example_count is None:
            return
        same_shape = got == self.example_count
        same_single_value = (
            got == 1 and self.example_count == 1
            and self.checked_rows.get(norm_sql)
            and self.example_rows
            and self.checked_rows[norm_sql][0] == self.example_rows[0]
        )
        if same_shape and (got != 1 or same_single_value):
            return
        variants = loosen_string_predicates(sql)
        if got == 1 and self.example_count == 1:
            # A scalar aggregate always returns one row. A different scalar
            # value is only weak evidence for a LIKE repair, so do not spend
            # the whole remaining budget on pattern variants.
            numeric_literal = re.search(r"=\s*'\d+(?:\.\d+)?'", sql)
            variants = variants[:2] if numeric_literal else variants[:1]
        fresh = []
        for variant in variants:
            norm_variant = _norm_sql(variant)
            if norm_variant in self.checked_ok:
                continue
            if not any(_norm_sql(item) == norm_variant for item in self.pending):
                fresh.append(variant)
        self.pending.extend(fresh)

    def _queue_global_aggregate_variant(self, sql: str) -> None:
        norm_sql = _norm_sql(sql)
        got = self.checked_count.get(norm_sql)
        if got != 1 or self.example_count != 1 or self._example_is_empty:
            return
        rows = self.checked_rows.get(norm_sql)
        if rows and self.example_rows and rows[0] == self.example_rows[0]:
            return
        schema = self.schema_info or {"tables": {}}
        variants = global_aggregate_variants(sql, schema)
        if "COUNT(*)" not in sql.upper():
            variants += drop_join_variants(sql, schema)
        literals = re.findall(r"'([^']+)'", sql)
        if any(literal.lower() not in self.question.lower() for literal in literals) \
                and all(literal.lower() not in self.question.lower() for literal in literals):
            variants += global_aggregate_variants(sql, schema, drop_filters=True)
        fresh = [variant for variant in variants
                 if _norm_sql(variant) not in self.checked_ok
                 and not any(_norm_sql(item) == _norm_sql(variant) for item in self.pending)]
        self.pending[:0] = fresh

    def _queue_count_variants(self, sql: str) -> None:
        if self._example_is_empty:
            return
        variants = count_star_variants(sql)
        if self.use_count_distinct_rewrites:
            variants += count_column_distinct_variants(sql)
        if self.use_semantic_count_rewrites:
            variants += semantic_count_variants(
                sql, self.schema_info or {"tables": {}}, self.question,
            )
            variants += group_by_projection_variants(sql)
        fresh = []
        for variant in variants:
            norm_variant = _norm_sql(variant)
            if norm_variant in self.checked_ok:
                continue
            if not any(_norm_sql(item) == norm_variant for item in self.pending):
                fresh.append(variant)
        self.pending[:0] = fresh

    def _queue_projection_variants(self, sql: str) -> None:
        if not self.use_column_permutation:
            return
        norm_sql = _norm_sql(sql)
        rows = self.checked_rows.get(norm_sql)
        cols = self.checked_cols.get(norm_sql)
        if rows is None or self.checked_match.get(norm_sql):
            return

        variants: List[str] = []
        variants.extend(self._row_agreement_variants(sql, rows))
        variants.extend(permuted_variants(sql, rows, self.example_rows))
        if self.example_cols and cols:
            variants.extend(projection_repairs(
                sql, self.example_cols, cols, rows, self.example_rows))

        fresh = [v for v in variants
                 if v and not any(_norm_sql(v) == _norm_sql(x) for x in self.candidate_sqls) 
                 and not any(_norm_sql(v) == _norm_sql(x) for x in self.pending)]
        if not fresh:
            return

        try:
            at = self.candidate_sqls.index(sql) + 1
        except ValueError:
            at = len(self.candidate_sqls)
        self.candidate_sqls[at:at] = fresh
        if rows and self.example_cols and cols \
                and len(cols) != len(self.example_cols):
            self.pending[:0] = fresh
        else:
            self.pending.extend(fresh)

    def _queue_shape_variants(self, sql: str, executed: bool) -> None:
        variants = []
        variant = extreme_subquery_variant(sql, self.question)
        if variant:
            variants.append(variant)
        variant = total_casualty_variant(sql, self.question)
        if variant:
            variants.append(variant)
        variants.extend(foreign_key_bridge_variants(sql, self.schema_info or {}))
        variants.extend(foreign_key_join_variants(sql, self.schema_info or {}))
        if executed:
            variants.extend(drop_join_variants(sql, self.schema_info or {}))
            if not re.search(r"\b(?:never|not|without)\b", self.question, re.I):
                variant = drop_where_variant(sql)
                if variant:
                    variants.append(variant)
            join_variant = inner_join_variant(sql)
            if join_variant:
                variants.append(join_variant)
        variants.extend(group_by_projection_variants(sql))
        constructed = project_from_example(sql, self.example_cols, self.schema_info or {})
        if constructed:
            variants.append(constructed)
        if executed:
            variant = limit_one_variant(sql, self.question)
            if variant:
                if _norm_sql(variant) not in self.checked_ok \
                        and not any(_norm_sql(item) == _norm_sql(variant) for item in self.pending):
                    self.pending.insert(0, variant)
        fresh = []
        for variant in variants:
            norm_variant = _norm_sql(variant)
            if norm_variant in self.checked_ok:
                continue
            if any(_norm_sql(item) == norm_variant for item in self.pending):
                continue
            if any(_norm_sql(item) == norm_variant for item in self.candidate_sqls):
                continue
            if any(_norm_sql(item) == norm_variant for item in self.fallback_shape):
                continue
            fresh.append(variant)
        self.fallback_shape.extend(fresh)

    def _row_agreement_variants(self, sql: str,
                                rows: Sequence) -> List[str]:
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
            if variant and variant != sql and not any(_norm_sql(v) == _norm_sql(variant) for v in out):
                out.append(variant)
        return out

    def _pick_submission(self) -> str:
        """Rank by the signals we observe - prefer complete SQL from candidates."""
        draft_norm = _norm_sql(self.original_sql)
        
        # Build a map of normalized SQL -> best available full SQL
        # Priority: candidate_sqls (full) > checked_original (may be truncated)
        sql_map: Dict[str, str] = {}
        
        # First add candidates (these have full SQL)
        for sql in self.candidate_sqls:
            sql_map[_norm_sql(sql)] = sql
        
        # Then add checked_original for any not in candidates
        for norm, full in self.checked_original.items():
            if norm not in sql_map:
                sql_map[norm] = full
        
        # Add original as fallback
        sql_map[draft_norm] = self.original_sql
        
        # Only consider SQLs that were actually executed (in checked_ok or checked_match)
        all_checked = set(self.checked_ok.keys()) | set(self.checked_match.keys())
        
        # Build ranked list from checked SQLs only
        candidate_order = {_norm_sql(s): i for i, s in enumerate(self.candidate_sqls)}
        
        def sort_key(norm: str):
            # Priority: matched example > executed ok > candidate order > original
            matched = self.checked_match.get(norm, False)
            ok = self.checked_ok.get(norm, False)
            order = candidate_order.get(norm, 999)
            is_draft = (norm == draft_norm)
            return (not matched, not ok, order, is_draft,
                    self.checked_order.get(norm, 999))
        
        ranked_norms = sorted([n for n in all_checked if n in sql_map], key=sort_key)
        ranked = [sql_map[n] for n in ranked_norms]
        
        # Ensure original is last as fallback
        if self.original_sql not in ranked:
            ranked.append(self.original_sql)

        # With EMPTY example, column names decide
        if self._example_is_empty and self.example_cols:
            want = [str(c).lower() for c in self.example_cols]
            # Prefer the expression described by the example even when the
            # candidate aliases it (SQLite otherwise reports only the alias).
            for sql in ranked:
                signatures = projection_signatures(sql)
                if len(signatures) == len(want) and all(
                        _norm_sql(wanted) in signature
                        for wanted, signature in zip(want, signatures)):
                    return sql
            for sql in ranked:
                norm = _norm_sql(sql)
                cols = self.checked_cols.get(norm)
                if cols and [str(c).lower() for c in cols] == want:
                    return sql

        # Priority 1: matches_example AND schema-valid
        for sql in ranked:
            norm = _norm_sql(sql)
            if self.checked_match.get(norm):
                if self.schema_info and not validate_column_names(self.schema_info, sql):
                    return sql
        
        # Priority 2: matches_example (even if schema-gate fails)
        for sql in ranked:
            norm = _norm_sql(sql)
            if self.checked_match.get(norm):
                return sql
        
        # Priority 3: executed without error AND schema-valid
        for sql in ranked:
            norm = _norm_sql(sql)
            if self.checked_ok.get(norm) is True:
                if self.schema_info and not validate_column_names(self.schema_info, sql):
                    return sql
        
        # Priority 4: executed without error
        for sql in ranked:
            norm = _norm_sql(sql)
            if self.checked_ok.get(norm) is True:
                return sql
        
        # Priority 5: unchecked original (fallback)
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
