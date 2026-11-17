"""Add or remove DISTINCT according to the published example's row count.

The example publishes how many rows the reference query returned. A candidate
that returns MORE rows than the example may be dropping duplicates that the
reference query removed with DISTINCT; a candidate that returns FEWER rows
than the example may be removing rows the reference kept, because the
reference query did NOT apply DISTINCT.

When the example's own rows contain duplicates, the reference query
definitely did not apply DISTINCT, which is an exact signal rather than a
row-count heuristic.
"""
from typing import List, Optional, Sequence

try:  # repository-root layout
    import sqlglot
    from sqlglot import exp
except ImportError:  # pragma: no cover
    sqlglot = None
    exp = None


def example_has_duplicates(example_rows: Sequence[Sequence]) -> bool:
    """Does the example contain the same row twice?"""
    if not example_rows:
        return False
    seen = set()
    for row in example_rows:
        key = tuple("" if c is None else str(c) for c in row)
        if key in seen:
            return True
        seen.add(key)
    return False


def distinct_state(sql: str) -> Optional[bool]:
    """True if the top-level projection applies DISTINCT, False if not, None
    when the query could not be parsed or has no top-level SELECT."""
    if sqlglot is None:
        return None
    try:
        parsed = sqlglot.parse(sql, read="sqlite")[0]
    except Exception:
        return None
    for node in parsed.walk():
        if isinstance(node, exp.Select):
            return node.args.get("distinct") is not None
    return None


def distinct_variants(sql: str, candidate_rows: Optional[Sequence] = None,
                      example_rows: Optional[Sequence] = None,
                      example_count: Optional[int] = None
                      ) -> List[str]:
    """Variants of `sql` with DISTINCT added or removed.

    The direction is decided by the evidence:
      * the example contains duplicate rows -> the reference did not use
        DISTINCT, so try removing it;
      * the candidate returned more rows than the example -> try adding it;
      * the candidate returned fewer rows than the example -> try removing it.
    When the evidence is absent, both directions are offered.
    """
    if sqlglot is None:
        return []

    has_distinct = distinct_state(sql)
    if has_distinct is None:
        return []

    wanted: List[bool] = []
    if example_rows is not None and example_has_duplicates(example_rows):
        wanted = [False]
    elif candidate_rows is not None and example_count is not None:
        got, want = len(candidate_rows), example_count
        if got > want:
            wanted = [True]
        elif got < want:
            wanted = [False]
    if not wanted:
        wanted = [True, False] if not has_distinct else [False, True]

    out: List[str] = []
    for want in wanted:
        if want == has_distinct:
            continue
        try:
            parsed = sqlglot.parse(sql, read="sqlite")[0]
        except Exception:
            return out
        for node in parsed.walk():
            if isinstance(node, exp.Select):
                if want:
                    node.set("distinct", exp.Distinct())
                else:
                    node.set("distinct", None)
                break
        try:
            variant = parsed.sql(dialect="sqlite")
        except Exception:
            continue
        if variant and variant != sql and variant not in out:
            out.append(variant)
    return out
