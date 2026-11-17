"""Re-project a candidate so its columns line up with the example's.

The evaluation compares rows cell-by-cell in order, so the ORDER OF THE CELLS
INSIDE A ROW matters. A candidate that computes the right values in the wrong
projection order therefore fails `matches_example` even though it is
semantically the right answer.

Three independent signals decide the target layout, in order of reliability:

  1. the example's ROW VALUES: a candidate column whose values agree with an
     example column is that example column. This works even when the
     reference used aliases, and it works across different queries that
     compute the same thing.
  2. the example's COLUMN NAMES: SQLite names an unaliased projection after
     its expression (COUNT(*) -> "count(*)", City -> "City").
  3. the example's rows alone, for a candidate with the same width.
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


def column_agreement(candidate_rows: Sequence[Sequence],
                     example_rows: Sequence[Sequence]) -> Dict[int, int]:
    """Map each candidate column to the example column it agrees with.

    A candidate column agrees with an example column when the two produce the
    same sequence of cell values in the same row order.
    """
    if not candidate_rows or not example_rows:
        return {}
    ncols = len(candidate_rows[0])
    if not example_rows or len(example_rows[0]) != ncols:
        return {}

    cand_cols = [[_cells(r)[j] for r in candidate_rows] for j in range(ncols)]
    ex_cols = [[_cells(r)[k] for r in example_rows]
               for k in range(len(example_rows[0]))]

    agree: Dict[int, int] = {}
    for j, cseq in enumerate(cand_cols):
        for k, eseq in enumerate(ex_cols):
            if cseq == eseq:
                agree[j] = k
                break
    return agree


def permutation_from_agreement(agreement: Dict[int, int],
                                ncols: int) -> Optional[List[int]]:
    """The example-column -> candidate-column permutation the agreement implies.

    Returns None unless every column is accounted for exactly once.
    """
    if len(agreement) != ncols:
        return None
    if len(set(agreement.values())) != ncols:
        return None
    perm = [0] * ncols
    for j, k in agreement.items():
        if not (0 <= j < ncols and 0 <= k < ncols):
            return None
        perm[k] = j
    return perm


def rewrite_projection(sql: str, perm: Sequence[int],
                       strip_alias: bool = True) -> Optional[str]:
    """Rewrite the top-level projection so column k takes original column
    `perm[k]`."""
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
            order = node.args.get("order")
            if order:
                for o in order.expressions:
                    # an ORDER BY <ordinal> would silently change meaning
                    if isinstance(o, exp.Ordered) and isinstance(o.this, exp.Literal):
                        return None
            new = []
            for j in perm:
                e = exprs[j]
                if strip_alias and isinstance(e, exp.Alias):
                    e = e.this
                new.append(e)
            node.set("expressions", new)
            try:
                out = parsed.sql(dialect="sqlite")
            except Exception:
                return None
            return out if out != sql else None
    return None
