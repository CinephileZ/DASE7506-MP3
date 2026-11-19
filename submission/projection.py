"""Reconstruct the reference query's projection from the published example.

The evaluation compares rows cell-by-cell in order, so the ORDER OF THE CELLS
INSIDE A ROW matters. A candidate that selects the right values in the wrong
projection order therefore fails `matches_example` even though it is
semantically the right answer.

The example publishes the reference query's default column names (SQLite names
an unaliased projection after its expression: COUNT(*) -> "count(*)", City ->
"City") and its rows. Together they pin down the target layout, which lets a
candidate with the right content but the wrong shape be rewritten:

  * same number of columns -> find the permutation that lines the cells up;
  * too many columns -> find the subset that the example's names select;
  * too few columns -> nothing can be invented, so no repair is attempted.
"""
import re
import copy
from typing import Dict, List, Optional, Sequence, Tuple

try:  # repository-root layout
    import sqlglot
    from sqlglot import exp
except ImportError:  # pragma: no cover
    sqlglot = None
    exp = None


def _norm(name) -> str:
    return re.sub(r"\s+", " ", str(name)).strip().lower()


def _cells(row) -> List[str]:
    return ["" if c is None else str(c) for c in row]


def _projection(sql: str) -> Optional[List]:
    if sqlglot is None:
        return None
    try:
        parsed = sqlglot.parse(sql, read="sqlite")[0]
    except Exception:
        return None
    for node in parsed.walk():
        if isinstance(node, exp.Select):
            return list(node.expressions)
    return None


def _has_ordinal_order(sql: str) -> bool:
    """An ORDER BY 2 would silently change meaning when columns are dropped."""
    if sqlglot is None:
        return True
    try:
        parsed = sqlglot.parse(sql, read="sqlite")[0]
    except Exception:
        return True
    for node in parsed.walk():
        if isinstance(node, exp.Select):
            order = node.args.get("order")
            if order:
                for o in order.expressions:
                    if isinstance(o, exp.Ordered) and isinstance(o.this, exp.Literal):
                        return True
    return False


def _expr_names(exprs: Sequence) -> Tuple[List[str], List[str]]:
    """(aliased name, expression text) for each projection expression."""
    aliased, expr_text = [], []
    for e in exprs:
        if isinstance(e, exp.Alias):
            aliased.append(_norm(e.alias))
            try:
                expr_text.append(_norm(e.this.sql(dialect="sqlite")))
            except Exception:
                expr_text.append("")
        else:
            aliased.append("")
            try:
                expr_text.append(_norm(e.sql(dialect="sqlite")))
            except Exception:
                expr_text.append("")
    return aliased, expr_text


def _bare_name(expr) -> str:
    """The column name of a projection expression, without the table prefix.

    SQLite names an unaliased projection after the COLUMN, not after the
    qualified reference: `museum.Open_Year` is reported as "Open_Year". The
    example publishes those names, so the comparison has to drop the
    qualifier.
    """
    if expr is None:
        return ""
    if isinstance(expr, exp.Alias):
        expr = expr.this
    if isinstance(expr, exp.Column):
        return _norm(expr.name)
    return ""


def _match_by_names(example_cols: Sequence[str],
                    cand_aliased: Sequence[str],
                    cand_expr: Sequence[str],
                    cand_bare: Optional[Sequence[str]] = None) -> Optional[List[int]]:
    """Match example columns to candidate columns by name."""
    ex = [_norm(c) for c in example_cols]
    n = len(ex)
    used = set()
    perm: List[Optional[int]] = [None] * n

    def take(k: int, j: int):
        perm[k] = j
        used.add(j)

    # Pass 0: the bare column name, which is what SQLite reports for an
    # unaliased projection.
    if cand_bare is not None:
        for k, name in enumerate(ex):
            for j, bare in enumerate(cand_bare):
                if j in used:
                    continue
                if bare and bare == name:
                    take(k, j)
                    break

    # Pass 1: exact match on the expression text (ignoring any alias).
    for k, name in enumerate(ex):
        if perm[k] is not None:
            continue
        for j, text in enumerate(cand_expr):
            if j in used:
                continue
            if text == name:
                take(k, j)
                break

    # Pass 2: exact match on the alias.
    for k, name in enumerate(ex):
        if perm[k] is not None:
            continue
        for j, alias in enumerate(cand_aliased):
            if j in used:
                continue
            if alias and alias == name:
                take(k, j)
                break

    # Pass 3: the example names an aggregate the candidate aliased, e.g.
    # "count(*)" against "COUNT(*) AS Employee_count".
    for k, name in enumerate(ex):
        if perm[k] is not None:
            continue
        for j, text in enumerate(cand_expr):
            if j in used:
                continue
            if text and (text.startswith(name) or name.startswith(text)):
                take(k, j)
                break

    if any(p is None for p in perm):
        return None
    return [p for p in perm]


def _match_by_values(example_rows: Sequence[Sequence],
                     candidate_rows: Sequence[Sequence],
                     ncols: int) -> Optional[List[int]]:
    """Infer the layout from which cells line up with the example's rows."""
    if not candidate_rows or not example_rows:
        return None
    votes: Dict[int, Dict[int, int]] = {}
    for er in example_rows[:8]:
        ecells = _cells(er)
        if len(ecells) != ncols:
            return None
        target = frozenset(ecells)
        for cr in candidate_rows[:8]:
            ccells = _cells(cr)
            if len(ccells) != ncols or frozenset(ccells) != target:
                continue
            for k, ev in enumerate(ecells):
                for j, cv in enumerate(ccells):
                    if cv == ev:
                        votes.setdefault(k, {})
                        votes[k][j] = votes[k].get(j, 0) + 1
                        break
    if len(votes) < ncols:
        return None
    perm: List[int] = []
    used = set()
    for k in range(ncols):
        tally = votes.get(k)
        if not tally:
            return None
        ranked = sorted(tally.items(), key=lambda kv: (-kv[1], kv[0]))
        pick = next((j for j, _ in ranked if j not in used), None)
        if pick is None:
            return None
        perm.append(pick)
        used.add(pick)
    return perm


def _rewrite(sql: str, keep: Sequence[int]) -> Optional[str]:
    """Rewrite the projection to select, in order, the original columns `keep`."""
    if sqlglot is None or not keep:
        return None
    exprs = _projection(sql)
    if exprs is None or len(exprs) != len(keep) and max(keep, default=-1) >= len(exprs):
        return None
    try:
        parsed = sqlglot.parse(sql, read="sqlite")[0]
    except Exception:
        return None
    for node in parsed.walk():
        if isinstance(node, exp.Select):
            exprs = list(node.expressions)
            if any(j < 0 or j >= len(exprs) for j in keep):
                return None
            # Dropping an aliased aggregate must not leave ORDER BY count or
            # HAVING count pointing at a now-nonexistent output name.
            dropped_aliases = {
                _norm(expression.alias): expression.this
                for index, expression in enumerate(exprs)
                if index not in keep and isinstance(expression, exp.Alias)
            }
            node.set("expressions", [exprs[j] for j in keep])
            if dropped_aliases:
                for clause in ("order", "having"):
                    root = node.args.get(clause)
                    if root is None:
                        continue
                    for column in list(root.walk()):
                        if not isinstance(column, exp.Column) or column.table:
                            continue
                        replacement = dropped_aliases.get(_norm(column.name))
                        if replacement is not None:
                            column.replace(copy.deepcopy(replacement))
            try:
                out = parsed.sql(dialect="sqlite")
                return out if out != sql else None
            except Exception:
                return None
    return None


def projection_repairs(sql: str, example_cols: Sequence[str],
                       candidate_cols: Sequence[str],
                       candidate_rows: Sequence[Sequence],
                       example_rows: Sequence[Sequence]) -> List[str]:
    """Rewrites of `sql` whose projection reproduces the example's shape."""
    if sqlglot is None:
        return []
    exprs = _projection(sql)
    if exprs is None:
        return []
    if _has_ordinal_order(sql):
        return []

    cand_aliased, cand_expr = _expr_names(exprs)
    cand_bare = [_bare_name(e) for e in exprs]
    target = len(example_cols)
    have = len(candidate_cols)
    out: List[str] = []

    def add(v):
        if v and v not in out:
            out.append(v)

    if have == target and target > 1:
        # same width: only the order can be wrong
        perm = _match_by_names(example_cols, cand_aliased, cand_expr, cand_bare)
        if perm is None:
            perm = _match_by_values(example_rows, candidate_rows, target)
        if perm is not None and perm != list(range(target)):
            add(_rewrite(sql, perm))

    elif have > target and target >= 1:
        # too wide: the example's names select a subset of the projection
        chosen = _select_subset(example_cols, cand_aliased, cand_expr,
                                candidate_rows, example_rows, target,
                                cand_bare)
        if chosen:
            add(_rewrite(sql, chosen))

    return out


def _select_subset(example_cols: Sequence[str],
                   cand_aliased: Sequence[str],
                   cand_expr: Sequence[str],
                   candidate_rows: Sequence[Sequence],
                   example_rows: Sequence[Sequence],
                   target: int,
                   cand_bare: Optional[Sequence[str]] = None) -> Optional[List[int]]:
    """Choose which candidate columns the reference query selected."""
    n = len(cand_aliased)
    ex = [_norm(c) for c in example_cols]

    # Prefer a name-driven choice: each example column names one candidate.
    chosen: List[int] = []
    used = set()
    for name in ex:
        pick = None
        if cand_bare is not None:
            for j, bare in enumerate(cand_bare):
                if j not in used and bare and bare == name:
                    pick = j
                    break
        if pick is None:
            for j, text in enumerate(cand_expr):
                if j not in used and text == name:
                    pick = j
                    break
        if pick is None:
            for j, alias in enumerate(cand_aliased):
                if j not in used and alias and alias == name:
                    pick = j
                    break
        if pick is None:
            for j, text in enumerate(cand_expr):
                if j not in used and text and (text.startswith(name)
                                               or name.startswith(text)):
                    pick = j
                    break
        if pick is None:
            chosen = []
            break
        chosen.append(pick)
        used.add(pick)
    if len(chosen) == target and len(set(chosen)) == target:
        return chosen

    # Fall back to the values: the example's rows tell us which columns carry
    # the values that survived.
    if not example_rows or not candidate_rows:
        return None
    er = _cells(example_rows[0])
    if len(er) != target:
        return None
    target_set = frozenset(er)
    for cr in candidate_rows[:8]:
        ccells = _cells(cr)
        # a candidate row must contain the example row's values
        pool = list(ccells)
        picked: List[int] = []
        ok = True
        for v in er:
            if v not in pool:
                ok = False
                break
            j = pool.index(v)
            picked.append(ccells.index(pool[j]))
            pool[j] = "\x00consumed"
        if not ok or len(set(picked)) != target:
            continue
        # verify against a second example row when available
        if len(example_rows) > 1:
            er2 = _cells(example_rows[1])
            if len(er2) == target:
                ccells2 = _cells(candidate_rows[1]) if len(candidate_rows) > 1 else []
                if len(ccells2) == len(ccells):
                    if [ccells2[j] for j in picked] != er2:
                        continue
        return picked
    return None
