"""Repair a query whose values are right but whose columns are in the wrong order.

The evaluation compares rows cell-by-cell in order, so the ORDER OF THE CELLS
INSIDE A ROW matters. A candidate that selects the right values in the wrong
projection order therefore fails `matches_example` even though it is
semantically the right answer.

The task observation publishes the expected rows, so the target cell layout is
observable. This module infers, from a candidate's own result rows, which
column permutation would line the candidate up with the example, and rewrites
the query's projection accordingly.
"""
from typing import Dict, List, Optional, Sequence

try:  # repository-root layout
    import sqlglot
    from sqlglot import exp
except ImportError:  # pragma: no cover
    sqlglot = None
    exp = None


def _cells(row) -> List[str]:
    return ["" if c is None else str(c) for c in row]


def infer_column_permutation(candidate_rows: Sequence[Sequence],
                             example_rows: Sequence[Sequence],
                             ncols: int) -> Optional[List[int]]:
    """Find `perm` with example_row[k][c] == candidate_row[perm[c]].

    Returns the list of candidate-column indices that should occupy the
    example's column positions, or None when no consistent permutation exists.
    """
    if not candidate_rows or not example_rows or ncols <= 1:
        return None
    if len(candidate_rows[0]) != ncols:
        return None

    cand_sets = [frozenset(_cells(r)) for r in candidate_rows]
    votes: Dict[int, Dict[int, int]] = {}

    for er in example_rows:
        ecells = _cells(er)
        if len(ecells) != ncols:
            return None
        target = frozenset(ecells)
        # candidate rows that carry exactly the example row's values
        matched = [r for r, s in zip(candidate_rows, cand_sets) if s == target]
        if not matched:
            continue
        for cr in matched:
            ccells = _cells(cr)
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


def permute_projection(sql: str, perm: Sequence[int]) -> Optional[str]:
    """Rewrite the top-level projection so column k selects original column
    `perm[k]`. Returns None when the rewrite is not safe."""
    if sqlglot is None or not perm:
        return None
    try:
        parsed = sqlglot.parse(sql, read="sqlite")[0]
    except Exception:
        return None

    for node in parsed.walk():
        if isinstance(node, exp.Select):
            exprs = list(node.expressions)
            if len(exprs) != len(perm):
                return None
            # An ORDER BY <ordinal> would silently point at a different column.
            order = node.args.get("order")
            if order:
                for o in order.expressions:
                    if isinstance(o, exp.Ordered) and isinstance(o.this, exp.Literal):
                        return None
            node.set("expressions", [exprs[j] for j in perm])
            try:
                return parsed.sql(dialect="sqlite")
            except Exception:
                return None
    return None


def permuted_variants(sql: str, candidate_rows: Sequence[Sequence],
                      example_rows: Sequence[Sequence]) -> List[str]:
    """All projection permutations of `sql` that could line up with the example."""
    out: List[str] = []
    if not candidate_rows:
        return out
    ncols = len(candidate_rows[0])
    perm = infer_column_permutation(candidate_rows, example_rows, ncols)
    if perm is None:
        return out
    variant = permute_projection(sql, perm)
    if variant and variant != sql:
        out.append(variant)
    return out
