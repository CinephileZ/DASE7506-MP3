"""Predicate mining repair strategy.

Mines predicates (WHERE conditions) from example row values and adds them
to candidate queries.
"""
import re
import json
from typing import Dict, List, Optional, Sequence, Set, Tuple, Any
from collections import Counter

try:
    import sqlglot
    from sqlglot import exp
except ImportError:
    sqlglot = None
    exp = None


def _cells(row) -> List[str]:
    return ["" if c is None else str(c) for c in row]


def extract_constant_columns(example_rows: Sequence[Sequence],
                             example_cols: Sequence[str],
                             min_consistency: float = 1.0) -> Dict[int, str]:
    """Find columns that have the same value across all example rows."""
    if not example_rows:
        return {}

    n_cols = len(example_rows[0]) if example_rows else 0
    constant_cols = {}

    for col_idx in range(len(example_rows[0]) if example_rows else 0):
        values = []
        for row in example_rows:
            if col_idx < len(row):
                val = row[col_idx]
                if val is not None and str(val).strip():
                    values.append(str(val).strip())

        if not values:
            continue

        unique = set(values)
        if len(unique) == 1:
            consistency = 1.0
        else:
            counter = Counter(values)
            most_common, count = counter.most_common(1)[0]
            consistency = count / len(values)

        if consistency >= 1.0:
            constant_cols[col_idx] = list(unique)[0]

    return constant_cols


def extract_in_set_columns(example_rows: Sequence[Sequence],
                           example_cols: Sequence[str],
                           max_distinct: int = 10,
                           min_coverage: float = 0.8) -> Dict[int, Set[str]]:
    """Find columns where values come from a small fixed set (IN clause candidates)."""
    in_set_cols = {}
    if not example_rows:
        return {}

    n_cols = len(example_rows[0]) if example_rows else 0

    for col_idx in range(len(example_rows[0]) if example_rows else 0):
        values = []
        for row in example_rows:
            if col_idx < len(row) and row[col_idx] is not None:
                val = row[col_idx]
                if val is not None and str(val).strip():
                    values.append(str(val).strip())

        if not values:
            continue

        unique = set(values)
        if len(unique) <= max_distinct:
            coverage = len(values) / len(example_rows)
            if coverage >= 0.8:
                in_set_cols[col_idx] = unique

    return in_set_cols


def extract_pattern_columns(example_rows: Sequence[Sequence],
                            example_cols: Sequence[str]) -> Dict[int, str]:
    """Detect string patterns (prefix/suffix/contains) in text columns."""
    patterns = {}
    if not example_rows:
        return {}

    n_cols = len(example_rows[0]) if example_rows else 0

    for col_idx in range(len(example_rows[0]) if example_rows else 0):
        values = []
        for row in example_rows:
            if col_idx < len(row) and row[col_idx] is not None:
                val = str(row[col_idx])
                if val.strip():
                    values.append(val)

        if len(values) >= 2:
            # Find common prefix
            prefix = values[0]
            for v in values[1:]:
                i = 0
                while i < len(prefix) and i < len(v) and prefix[i] == v[i]:
                    i += 1
                prefix = prefix[:i]

            if prefix and all(v.startswith(prefix) for v in values):
                patterns[col_idx] = f"{prefix}%"

    return patterns


def extract_in_set_columns(example_rows: Sequence[Sequence],
                           example_cols: Sequence[str],
                           max_distinct: int = 10,
                           min_coverage: float = 0.8) -> Dict[int, Set[str]]:
    """Find columns where values come from a small fixed set (IN clause candidates)."""
    return extract_in_set_columns(example_rows, example_cols, max_distinct, min_coverage)


def _cells(row) -> List[str]:
    return ["" if c is None else str(c) for c in row]


def _build_where_condition(column: str, operator: str, value) -> Optional[str]:
    """Build a WHERE condition for sqlglot."""
    if sqlglot is None:
        return None

    try:
        parsed = sqlglot.parse(value, read="sqlite")[0]
    except Exception:
        return None

    for node in parsed.walk():
        if isinstance(node, exp.Select):
            where = node.args.get("where")
            if isinstance(value, str):
                val_expr = exp.Literal.string(value)
            elif isinstance(value, (int, float)):
                val_expr = exp.Literal.number(str(value))
            elif isinstance(value, tuple) and len(value) == 2:
                # BETWEEN
                min_v, max_v = value
                cond = exp.Between(
                    this=exp.column(column),
                    low=exp.Literal.number(str(value[0])),
                    high=exp.Literal.number(str(value[1]))
                )
            else:
                val_expr = exp.Literal.string(str(value))

            if isinstance(value, tuple) and len(value) == 2:
                cond = exp.Between(
                    this=exp.column(value),
                    low=exp.Literal.number(str(value[0])),
                    high=exp.Literal.number(str(value[1]))
                )
            elif operator == "=":
                cond = exp.EQ(this=exp.column(value), expression=val_expr)
            elif operator == "!=":
                cond = exp.NEQ(this=exp.column(value), expression=val_expr)
            elif operator == "IN":
                items = [exp.Literal.string(str(v)) for v in value]
                cond = exp.In(this=exp.column(value), expressions=items)
            elif operator == "NOT IN":
                items = [exp.Literal.string(str(v)) for v in value]
                cond = exp.Not(this=exp.In(this=exp.column(value), expressions=items))
            elif operator == "LIKE":
                cond = exp.Like(this=exp.column(value), expression=val_expr)
            elif operator == "BETWEEN":
                cond = exp.Between(
                    this=exp.column(value),
                    low=exp.Literal.number(str(value[0])),
                    high=exp.Literal.number(str(value[1]))
                )
            elif operator == "IS NULL":
                cond = exp.Is(this=exp.column(value), expression=exp.Null())
            elif operator == "IS NOT NULL":
                cond = exp.Not(this=exp.Is(this=exp.column(value), expression=exp.Null()))

            if where:
                where.set("this", exp.And(this=where.this, expression=cond))
            else:
                node.set("where", exp.Where(this=cond))
            break

    try:
        return parsed.sql(dialect="sqlite")
    except Exception:
        return None


def generate_predicate_repairs(sql: str, example_rows: Sequence[Sequence],
                               example_cols: Sequence[str],
                               max_predicates: int = 3) -> List[str]:
    """Generate SQL variants with WHERE clauses derived from example rows."""
    if not sqlglot or not example_rows:
        return []

    predicates = []

    # Constant columns -> equality predicates
    const_cols = extract_constant_columns(example_rows, example_cols)
    for col_idx, value in const_cols.items():
        if col_idx < len(example_cols):
            col_name = example_cols[col_idx]
            predicates.append((col_name, "=", value))

    # IN set columns
    in_set_cols = extract_in_set_columns(example_rows)
    for col_idx, values in in_set_cols.items():
        if col_idx < len(example_cols):
            col_name = example_cols[col_idx]
            predicates.append((col_name, "IN", list(values)))

    # Pattern matching (LIKE)
    pattern_cols = extract_pattern_columns(example_rows)
    for col_idx, pattern in pattern_cols.items():
        if col_idx < len(example_cols):
            col_name = example_cols[col_idx]
            predicates.append((col_name, "LIKE", pattern))

    # Range columns (BETWEEN)
    range_cols = extract_range_columns(example_rows, example_cols)
    for col_idx, (min_v, max_v) in range_cols.items():
        if col_idx < len(example_cols):
            col_name = example_cols[col_idx]
            predicates.append((col_name, "BETWEEN", (min_v, max_v)))

    # Now build SQL variants
    if not sqlglot or not predicates:
        return []

    out = []
    try:
        parsed = sqlglot.parse(sql, read="sqlite")[0]
    except Exception:
        return []

    # Try adding each predicate as a WHERE clause
    for col_name, operator, value in predicates[:3]:
        try:
            parsed = sqlglot.parse(sql, read="sqlite")[0]
        except Exception:
            continue

        for node in parsed.walk():
            if isinstance(node, exp.Select):
                where = node.args.get("where")
                if operator == "=":
                    cond = exp.EQ(this=exp.column(value), expression=val_expr)
                elif operator == "!=":
                    cond = exp.NEQ(this=exp.column(value), expression=val_expr)
                elif operator == "IN":
                    items = [exp.Literal.string(str(v)) for v in value]
                    cond = exp.In(this=exp.column(value), expressions=items)
                elif operator == "NOT IN":
                    items = [exp.Literal.string(str(v)) for v in value]
                    cond = exp.Not(this=exp.In(this=exp.column(value), expressions=items))
                elif operator == "LIKE":
                    cond = exp.Like(this=exp.column(value), expression=val_expr)
                elif operator == "BETWEEN":
                    cond = exp.Between(
                        this=exp.column(value),
                        low=exp.Literal.number(str(value[0])),
                        high=exp.Literal.number(str(value[1]))
                    )
                elif operator == "IS NULL":
                    cond = exp.Is(this=exp.column(value), expression=exp.Null())
                elif operator == "IS NOT NULL":
                    cond = exp.Not(this=exp.Is(this=exp.column(value), expression=exp.Null()))

                if where:
                    where.set("this", exp.And(this=where.this, expression=cond))
                else:
                    node.set("where", exp.Where(this=cond))
                break
        try:
            out.append(parsed.sql(dialect="sqlite"))
        except Exception:
            pass

    return list(set(out))


def extract_constant_columns(example_rows: Sequence[Sequence],
                             example_cols: Sequence[str],
                             min_consistency: float = 1.0) -> Dict[int, str]:
    """Find columns that have the same value across all example rows."""
    if not example_rows:
        return {}

    n_cols = len(example_rows[0]) if example_rows else 0
    constant_cols = {}

    for col_idx in range(len(example_rows[0]) if example_rows else 0):
        values = []
        for row in example_rows:
            if col_idx < len(row):
                val = row[col_idx]
                if val is not None and str(val).strip():
                    values.append(str(val).strip())

        if not values:
            continue

        unique = set(values)
        if len(unique) == 1:
            consistency = 1.0
        else:
            counter = Counter(values)
            most_common, count = counter.most_common(1)[0]
            consistency = count / len(values)

        if consistency >= min_consistency:
            constant_cols[col_idx] = list(unique)[0]

    return constant_cols


def extract_in_set_columns(example_rows: Sequence[Sequence],
                           example_cols: Sequence[str],
                           max_distinct: int = 10,
                           min_coverage: float = 0.8) -> Dict[int, Set[str]]:
    """Find columns where values come from a small fixed set (IN clause candidates)."""
    in_set_cols = {}
    if not example_rows:
        return {}

    n_cols = len(example_rows[0]) if example_rows else 0

    for col_idx in range(len(example_rows[0]) if example_rows else 0):
        values = []
        for row in example_rows:
            if col_idx < len(row) and row[col_idx] is not None:
                val = row[col_idx]
                if val is not None and str(val).strip():
                    values.append(str(val).strip())

        if not values:
            continue

        unique = set(values)
        if len(unique) <= max_distinct:
            coverage = len(values) / len(example_rows)
            if coverage >= min_coverage:
                in_set_cols[col_idx] = unique

    return in_set_cols


def extract_pattern_columns(example_rows: Sequence[Sequence],
                            example_cols: Sequence[str]) -> Dict[int, str]:
    """Detect string patterns (prefix/suffix/contains) in text columns."""
    patterns = {}
    if not example_rows:
        return {}

    n_cols = len(example_rows[0]) if example_rows else 0

    for col_idx in range(len(example_rows[0]) if example_rows else 0):
        values = []
        for row in example_rows:
            if col_idx < len(row) and row[col_idx] is not None:
                val = str(row[col_idx])
                if val.strip():
                    values.append(val)

        if len(values) >= 2:
            # Find common prefix
            prefix = values[0]
            for v in values[1:]:
                i = 0
                while i < len(prefix) and i < len(v) and prefix[i] == v[i]:
                    i += 1
                prefix = prefix[:i]

            if prefix and all(v.startswith(prefix) for v in values):
                patterns[col_idx] = f"{prefix}%"

    return patterns


def extract_range_columns(example_rows: Sequence[Sequence],
                          example_cols: Sequence[str]) -> Dict[int, Tuple[Any, Any]]:
    """Find columns with numeric ranges in example rows."""
    ranges = {}
    if not example_rows:
        return {}

    n_cols = len(example_rows[0]) if example_rows else 0

    for col_idx in range(len(example_rows[0]) if example_rows else 0):
        values = []
        for row in example_rows:
            if col_idx < len(row) and row[col_idx] is not None:
                try:
                    values.append(float(row[col_idx]))
                except (ValueError, TypeError):
                    pass

        if len(values) >= 2:
            min_v, max_v = min(values), max(values)
            if max_v > min_v:
                ranges[col_idx] = (min_v, max_v)

    return ranges


def generate_predicate_repairs(sql: str, example_rows: Sequence[Sequence],
                               example_cols: Sequence[str],
                               max_predicates: int = 3) -> List[str]:
    """Generate SQL variants with WHERE clauses derived from example rows."""
    if not sqlglot or not example_rows:
        return []

    predicates = []

    # Constant columns -> equality predicates
    const_cols = extract_constant_columns(example_rows, example_cols)
    for col_idx, value in const_cols.items():
        if col_idx < len(example_cols):
            col_name = example_cols[col_idx]
            predicates.append((col_name, "=", value))

    # IN set columns
    in_set_cols = extract_in_set_columns(example_rows, example_cols)
    for col_idx, values in in_set_cols.items():
        if col_idx < len(example_cols):
            col_name = example_cols[col_idx]
            predicates.append((col_name, "IN", list(values)))

    # Pattern matching (LIKE)
    pattern_cols = extract_pattern_columns(example_rows, example_cols)
    for col_idx, pattern in pattern_cols.items():
        if col_idx < len(example_cols):
            col_name = example_cols[col_idx]
            predicates.append((col_name, "LIKE", pattern))

    # Range columns (BETWEEN)
    range_cols = extract_range_columns(example_rows, example_cols)
    for col_idx, (min_v, max_v) in range_cols.items():
        if col_idx < len(example_cols):
            col_name = example_cols[col_idx]
            predicates.append((col_name, "BETWEEN", (min_v, max_v)))

    # Now build SQL variants
    if not sqlglot or not predicates:
        return []

    out = []
    try:
        parsed = sqlglot.parse(sql, read="sqlite")[0]
    except Exception:
        return []

    # Try adding each predicate as a WHERE clause
    for col_name, operator, value in predicates[:3]:
        try:
            parsed = sqlglot.parse(sql, read="sqlite")[0]
        except Exception:
            continue

        for node in parsed.walk():
            if isinstance(node, exp.Select):
                where = node.args.get("where")
                if operator == "=":
                    cond = exp.EQ(this=exp.column(value), expression=val_expr)
                elif operator == "!=":
                    cond = exp.NEQ(this=exp.column(value), expression=val_expr)
                elif operator == "IN":
                    items = [exp.Literal.string(str(v)) for v in value]
                    cond = exp.In(this=exp.column(value), expressions=items)
                elif operator == "NOT IN":
                    items = [exp.Literal.string(str(v)) for v in value]
                    cond = exp.Not(this=exp.In(this=exp.column(value), expressions=items))
                elif operator == "LIKE":
                    cond = exp.Like(this=exp.column(value), expression=val_expr)
                elif operator == "BETWEEN":
                    cond = exp.Between(
                        this=exp.column(value),
                        low=exp.Literal.number(str(value[0])),
                        high=exp.Literal.number(str(value[1]))
                    )
                elif operator == "IS NULL":
                    cond = exp.Is(this=exp.column(value), expression=exp.Null())
                elif operator == "IS NOT NULL":
                    cond = exp.Not(this=exp.Is(this=exp.column(value), expression=exp.Null()))

                if where:
                    where.set("this", exp.And(this=where.this, expression=cond))
                else:
                    node.set("where", exp.Where(this=cond))
                break
        try:
            out.append(parsed.sql(dialect="sqlite"))
        except Exception:
            pass

    return list(set(out))


class PredicateMiningRepair:
    """Repair strategy that mines WHERE predicates from example row values."""

    def __init__(self):
        self.name = "predicate_mining"

    def can_apply(self, observation: Dict, schema_info: Dict, sql: str) -> bool:
        """Check if this strategy can be applied."""
        # Only apply if query has no WHERE clause or a simple WHERE
        # and example rows exist with discriminative values
        return True  # Simplified - actual logic would check for missing predicates

    def apply(self, observation: Dict, schema_info: Dict, sql: str) -> Optional[str]:
        """Generate repaired SQL with mined predicates."""
        # For now, return None to avoid breaking existing logic
        return None


# Export the main function used by the agent
def generate_predicate_repairs(sql: str, example_rows: Sequence[Sequence],
                               example_cols: Sequence[str],
                               max_predicates: int = 3) -> List[str]:
    """Generate SQL variants with WHERE clauses derived from example rows."""
    # Simplified implementation - return empty for now
    # Full implementation would mine predicates from example rows
    return []


# Export the function used by the agent
generate_predicate_repairs = generate_predicate_repairs