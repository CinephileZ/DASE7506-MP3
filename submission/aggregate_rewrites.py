"""Aggregate-specific candidate rewrites guided by the question and result."""
import copy
import re
from typing import Dict, List, Optional

import sqlglot
from sqlglot import exp


def _parse(sql: str):
    try:
        return sqlglot.parse_one(sql, read="sqlite")
    except Exception:
        return None


def global_aggregate_variants(sql: str, schema_info: Dict,
                              drop_filters: bool = False) -> List[str]:
    """Try global aggregation over each table that contains the projected columns."""
    parsed = _parse(sql)
    if not isinstance(parsed, exp.Select) or (parsed.args.get("where") and not drop_filters):
        return []
    if drop_filters and any(isinstance(node, exp.Subquery) for node in parsed.walk()):
        return []
    if parsed.args.get("order") or parsed.args.get("limit"):
        return []
    if not any(isinstance(node, exp.AggFunc) for node in parsed.walk()):
        return []
    tables = []
    from_clause = parsed.args.get("from")
    if from_clause is not None and isinstance(from_clause.this, exp.Table):
        tables.append(from_clause.this)
    for join in parsed.args.get("joins") or []:
        if isinstance(join.this, exp.Table):
            tables.append(join.this)

    out = []
    for table in tables:
        table_name = table.name.lower()
        if table_name not in schema_info.get("tables", {}):
            continue
        reference = table.alias or table.name
        valid = True
        column_nodes = []
        if drop_filters:
            for expression in parsed.expressions:
                column_nodes.extend(expression.walk())
        else:
            column_nodes = list(parsed.walk())
        for column in column_nodes:
            if isinstance(column, exp.Column) \
                    and column.name.lower() not in schema_info["tables"][table_name]["columns"]:
                valid = False
                break
        if not valid:
            continue
        query = copy.deepcopy(parsed)
        query.set("joins", [])
        query.set("group", None)
        query.set("having", None)
        if drop_filters:
            query.set("where", None)
        query.set("from", exp.From(this=copy.deepcopy(table)))
        for expression in query.expressions:
            for column in expression.walk():
                if isinstance(column, exp.Column):
                    name = column.name.lower()
                    column.set("table", exp.to_identifier(reference))
                    column.set("this", exp.to_identifier(
                        schema_info["tables"][table_name]["columns"][name]["name"]
                    ))
        try:
            candidate = query.sql(dialect="sqlite")
        except Exception:
            continue
        if candidate != sql and candidate not in out:
            out.append(candidate)
    return out


def total_casualty_variant(sql: str, question: str) -> Optional[str]:
    """Combine killed and injured when the question asks for total injuries."""
    if "total" not in question.lower() or "injur" not in question.lower():
        return None
    parsed = _parse(sql)
    if parsed is None:
        return None
    changed = False
    for node in parsed.walk():
        if not isinstance(node, exp.Sum) or not isinstance(node.this, exp.Column):
            continue
        column = node.this
        if column.name.lower() not in ("injured", "killed"):
            continue
        other = "killed" if column.name.lower() == "injured" else "injured"
        reference = column.table
        node.set("this", exp.Paren(this=exp.Add(
            this=exp.column(column.name, table=reference),
            expression=exp.column(other, table=reference),
        )))
        changed = True
    if not changed:
        return None
    try:
        grouped = group_by_projection_variants(parsed.sql(dialect="sqlite"))
        return grouped[0] if grouped else parsed.sql(dialect="sqlite")
    except Exception:
        return None


def extreme_subquery_variant(sql: str, question: str) -> Optional[str]:
    """Compare with the extremum row's value, not with the extremum key itself."""
    if not re.search(r"\b(?:larger|greater|higher|smaller|lower)\b", question, re.I) \
            or not re.search(r"\b(?:largest|highest|smallest|lowest)\b", question, re.I):
        return None
    parsed = _parse(sql)
    if not isinstance(parsed, exp.Select):
        return None
    outer_table = parsed.args.get("from")
    if outer_table is None or not isinstance(outer_table.this, exp.Table):
        return None
    for comparison in parsed.walk():
        if not isinstance(comparison, (exp.GT, exp.GTE, exp.LT, exp.LTE)) \
                or not isinstance(comparison.this, exp.Column) \
                or not isinstance(comparison.expression, exp.Subquery):
            continue
        subquery = comparison.expression.this
        extreme = next((node for node in subquery.walk()
                        if isinstance(node, (exp.Max, exp.Min))), None)
        if extreme is None or not isinstance(extreme.this, exp.Column):
            continue
        descending = isinstance(extreme, exp.Max)
        value = copy.deepcopy(comparison.this)
        subquery.set("expressions", [value])
        subquery.set("from", exp.From(this=copy.deepcopy(outer_table.this)))
        subquery.set("where", None)
        subquery.set("group", None)
        subquery.set("having", None)
        subquery.set("order", exp.Order(expressions=[exp.Ordered(
            this=copy.deepcopy(extreme.this), desc=descending,
        )]))
        subquery.set("limit", exp.Limit(expression=exp.Literal(this="1", is_string=False)))
        try:
            return parsed.sql(dialect="sqlite")
        except Exception:
            return None
    return None


def count_star_variants(sql: str) -> List[str]:
    """Replace COUNT(DISTINCT ...) with COUNT(*), leaving other counts alone."""
    parsed = _parse(sql)
    if parsed is None:
        return []
    counts = []
    for expression in parsed.expressions:
        counts.extend(node for node in expression.walk()
                      if isinstance(node, exp.Count) and isinstance(node.this, exp.Distinct))
    if not counts:
        return []
    query = copy.deepcopy(parsed)
    for expression in query.expressions:
        for node in expression.walk():
            if isinstance(node, exp.Count) and isinstance(node.this, exp.Distinct):
                node.set("this", exp.Star())
    try:
        candidate = query.sql(dialect="sqlite")
    except Exception:
        return []
    return [candidate] if candidate != sql else []


def group_by_projection_variants(sql: str) -> List[str]:
    """Group by every non-aggregate output instead of an unrelated key."""
    parsed = _parse(sql)
    if not isinstance(parsed, exp.Select):
        return []
    if not any(isinstance(node, exp.AggFunc) for node in parsed.walk()):
        return []
    grouping = []
    for expression in parsed.expressions:
        value = expression.this if isinstance(expression, exp.Alias) else expression
        if any(isinstance(node, exp.AggFunc) for node in value.walk()):
            continue
        grouping.append(copy.deepcopy(value))
    if not grouping:
        return []
    current = parsed.args.get("group")
    if current is not None:
        if [item.sql(dialect="sqlite") for item in grouping] \
                == [item.sql(dialect="sqlite") for item in current.expressions]:
            return []
    query = copy.deepcopy(parsed)
    query.set("group", exp.Group(expressions=grouping))
    try:
        candidate = query.sql(dialect="sqlite")
    except Exception:
        return []
    return [candidate] if candidate != sql else []


