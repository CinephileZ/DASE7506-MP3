"""Candidate repairs using execution shape and the published example."""
import copy
import re
from typing import Dict, List, Optional, Sequence

import sqlglot
from sqlglot import exp


def _parse(sql: str):
    try:
        return sqlglot.parse_one(sql, read="sqlite")
    except Exception:
        return None


def _tables(select: exp.Select) -> List[exp.Table]:
    tables = []
    from_clause = select.args.get("from")
    if from_clause is not None and isinstance(from_clause.this, exp.Table):
        tables.append(from_clause.this)
    for join in select.args.get("joins") or []:
        if isinstance(join.this, exp.Table):
            tables.append(join.this)
    return tables


def drop_where_variant(sql: str) -> Optional[str]:
    parsed = _parse(sql)
    if not isinstance(parsed, exp.Select) or not parsed.args.get("where"):
        return None
    parsed.set("where", None)
    try:
        return parsed.sql(dialect="sqlite")
    except Exception:
        return None


def drop_join_variants(sql: str, schema_info: Dict) -> List[str]:
    """Keep one table when every remaining column can be resolved there."""
    parsed = _parse(sql)
    if not isinstance(parsed, exp.Select) or not parsed.args.get("joins"):
        return []
    out = []
    for table in _tables(parsed):
        table_name = table.name.lower()
        if table_name not in schema_info.get("tables", {}):
            continue
        reference = table.alias or table.name
        valid = True
        for column in parsed.walk():
            if isinstance(column, exp.Column) \
                    and column.name.lower() not in schema_info["tables"][table_name]["columns"]:
                valid = False
                break
        if not valid:
            continue
        query = copy.deepcopy(parsed)
        query.set("joins", [])
        query.set("from", exp.From(this=copy.deepcopy(table)))
        for column in query.walk():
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


def inner_join_variant(sql: str) -> Optional[str]:
    parsed = _parse(sql)
    if parsed is None:
        return None
    changed = False
    for join in parsed.walk():
        if isinstance(join, exp.Join) and (
                "LEFT" in str(join.args.get("kind", "")).upper()
                or "LEFT" in str(join.args.get("side", "")).upper()):
            join.set("kind", "INNER")
            join.set("side", None)
            changed = True
    if not changed:
        return None
    try:
        return parsed.sql(dialect="sqlite")
    except Exception:
        return None


def left_join_coalesce_variant(sql: str, question: str) -> Optional[str]:
    """Keep zero-row entities in a negative aggregate threshold query."""
    if not re.search(r"\b(?:not|never|without|no)\b", question, re.I):
        return None
    parsed = _parse(sql)
    if not isinstance(parsed, exp.Select) or not parsed.args.get("having"):
        return None
    sums = [node for node in parsed.walk() if isinstance(node, exp.Sum)]
    if not sums:
        return None
    for join in parsed.walk():
        if isinstance(join, exp.Join):
            join.set("side", "LEFT")
            join.set("kind", None)
    for node in parsed.walk():
        if isinstance(node, exp.Sum):
            node.replace(exp.Coalesce(
                this=copy.deepcopy(node), expressions=[exp.Literal(this="0", is_string=False)],
            ))
    try:
        return parsed.sql(dialect="sqlite")
    except Exception:
        return None


def foreign_key_join_variants(sql: str, schema_info: Dict) -> List[str]:
    """Replace a JOIN condition with the declared FK between the same tables."""
    parsed = _parse(sql)
    if not isinstance(parsed, exp.Select):
        return []
    tables = _tables(parsed)
    references = {
        table.name.lower(): table.alias or table.name
        for table in tables
    }
    out = []
    for join in parsed.walk():
        if not isinstance(join, exp.Join) or not isinstance(join.this, exp.Table):
            continue
        right = join.this.name.lower()
        for left in [table.name.lower() for table in tables if table.name.lower() != right]:
            for foreign_key in schema_info.get("foreign_keys", []):
                endpoints = {foreign_key["table"], foreign_key["to_table"]}
                if endpoints != {left, right}:
                    continue
                if foreign_key["table"] not in references \
                        or foreign_key["to_table"] not in references:
                    continue
                from_reference = references[foreign_key["table"]]
                to_reference = references[foreign_key["to_table"]]
                condition = exp.EQ(
                    this=exp.column(foreign_key["from"], table=from_reference),
                    expression=exp.column(foreign_key["to_column"], table=to_reference),
                )
                current = join.args.get("on")
                if current and current.sql(dialect="sqlite") == condition.sql(dialect="sqlite"):
                    continue
                query = copy.deepcopy(parsed)
                target = next(
                    node for node in query.walk()
                    if isinstance(node, exp.Join) and isinstance(node.this, exp.Table)
                    and node.this.name.lower() == right
                )
                target.set("on", condition)
                try:
                    candidate = query.sql(dialect="sqlite")
                except Exception:
                    continue
                if candidate != sql and candidate not in out:
                    out.append(candidate)
    return out[:3]


def foreign_key_bridge_variants(sql: str, schema_info: Dict) -> List[str]:
    """Replace a direct JOIN with a two-edge FK path through one middle table."""
    parsed = _parse(sql)
    if not isinstance(parsed, exp.Select):
        return []
    tables = _tables(parsed)
    references = {table.name.lower(): table.alias or table.name for table in tables}
    foreign_keys = schema_info.get("foreign_keys", [])

    def edge(left, right, left_reference, right_reference):
        for foreign_key in foreign_keys:
            if {foreign_key["table"], foreign_key["to_table"]} != {left, right}:
                continue
            references_for = {left: left_reference, right: right_reference}
            return exp.EQ(
                this=exp.column(
                    foreign_key["from"], table=references_for[foreign_key["table"]],
                ),
                expression=exp.column(
                    foreign_key["to_column"], table=references_for[foreign_key["to_table"]],
                ),
            )
        return None

    out = []
    joins = list(parsed.args.get("joins") or [])
    for join_index, join in enumerate(joins):
        if not isinstance(join.this, exp.Table):
            continue
        right = join.this.name.lower()
        for left in [table.name.lower() for table in tables if table.name.lower() != right]:
            if edge(left, right, references[left], references[right]) is not None:
                continue
            for middle in schema_info.get("tables", {}):
                if middle in (left, right):
                    continue
                middle_reference = references.get(middle, middle)
                first = edge(left, middle, references[left], middle_reference)
                second = edge(middle, right, middle_reference, references[right])
                if first is None or second is None:
                    continue
                query = copy.deepcopy(parsed)
                query_joins = list(query.args.get("joins") or [])
                target = query_joins[join_index]
                target.set("on", second)
                query_joins = [
                    item for item in query_joins
                    if item is target or not isinstance(item.this, exp.Table)
                    or item.this.name.lower() != middle
                ]
                middle_table = next(
                    (copy.deepcopy(table) for table in tables
                     if table.name.lower() == middle),
                    exp.to_table(middle),
                )
                query_joins.insert(query_joins.index(target), exp.Join(
                    this=middle_table, kind="INNER", on=first,
                ))
                query.set("joins", query_joins)
                try:
                    candidate = query.sql(dialect="sqlite")
                except Exception:
                    continue
                if candidate != sql and candidate not in out:
                    out.append(candidate)
    return out[:2]


def direct_fk_shortcut_variants(sql: str, schema_info: Dict) -> List[str]:
    """Replace a multi-join path by a declared direct FK between its endpoints."""
    parsed = _parse(sql)
    if not isinstance(parsed, exp.Select) or len(_tables(parsed)) < 3:
        return []
    tables = _tables(parsed)
    out = []
    for left_table in tables:
        for right_table in tables:
            if left_table is right_table:
                continue
            left, right = left_table.name.lower(), right_table.name.lower()
            foreign_key = next((fk for fk in schema_info.get("foreign_keys", [])
                                if {fk["table"], fk["to_table"]} == {left, right}), None)
            if foreign_key is None:
                continue
            kept = {left, right}
            query = copy.deepcopy(parsed)
            left_ref = left_table.alias or left_table.name
            right_ref = right_table.alias or right_table.name
            references = {left: left_ref, right: right_ref}
            query.set("from", exp.From(this=copy.deepcopy(left_table)))
            condition = exp.EQ(
                this=exp.column(foreign_key["from"],
                                table=references[foreign_key["table"]]),
                expression=exp.column(foreign_key["to_column"],
                                      table=references[foreign_key["to_table"]]),
            )
            query.set("joins", [exp.Join(
                this=copy.deepcopy(right_table), kind="INNER", on=condition,
            )])
            valid = True
            for column in query.walk():
                if not isinstance(column, exp.Column):
                    continue
                name = column.name.lower()
                current = column.table.lower() if column.table else ""
                current_table = next(
                    (table.name.lower() for table in tables
                     if (table.alias or table.name).lower() == current),
                    current,
                )
                if current_table in kept \
                        and name in schema_info["tables"][current_table]["columns"]:
                    destinations = [current_table]
                else:
                    destinations = [table for table in kept
                                    if name in schema_info["tables"][table]["columns"]]
                if len(destinations) != 1:
                    valid = False
                    break
                destination = destinations[0]
                column.set("table", exp.to_identifier(references[destination]))
                column.set("this", exp.to_identifier(
                    schema_info["tables"][destination]["columns"][name]["name"]
                ))
            if not valid:
                continue
            try:
                candidate = query.sql(dialect="sqlite")
            except Exception:
                continue
            if candidate != sql and candidate not in out:
                out.append(candidate)
    return out[:3]


def regroup_derived_aggregate_variant(sql: str) -> Optional[str]:
    """Move a derived table's COUNT/GROUP BY/ORDER BY to the outer query."""
    parsed = _parse(sql)
    if not isinstance(parsed, exp.Select) or parsed.args.get("group"):
        return None
    for join in parsed.args.get("joins") or []:
        derived = join.this
        if not isinstance(derived, exp.Subquery) or not isinstance(derived.this, exp.Select):
            continue
        inner = derived.this
        inner_from = inner.args.get("from")
        if inner_from is None or not isinstance(inner_from.this, exp.Table):
            continue
        inner_order = inner.args.get("order")
        if not inner_order:
            continue
        ordered = next((item for item in inner_order.expressions
                        if any(isinstance(node, exp.Count) for node in item.walk())), None)
        if ordered is None and any(isinstance(node, exp.Count) for node in inner.walk()):
            ordered = inner_order.expressions[0]
        if ordered is None:
            continue
        grouping = []
        for expression in parsed.expressions:
            value = expression.this if isinstance(expression, exp.Alias) else expression
            if not any(isinstance(node, exp.AggFunc) for node in value.walk()):
                grouping.append(copy.deepcopy(value))
        if not grouping:
            continue
        table = copy.deepcopy(inner_from.this)
        if derived.alias:
            table.set("alias", exp.TableAlias(this=exp.to_identifier(derived.alias)))
        join.set("this", table)
        join.set("on", join.args.get("on"))
        parsed.set("group", exp.Group(expressions=grouping))
        parsed.set("order", exp.Order(expressions=[exp.Ordered(
            this=exp.Count(this=exp.Star()), desc=ordered.args.get("desc"),
        )]))
        parsed.set("limit", copy.deepcopy(inner.args.get("limit")))
        try:
            return parsed.sql(dialect="sqlite")
        except Exception:
            return None
    return None


def limit_one_variant(sql: str, question: str) -> Optional[str]:
    if not re.search(r"\b(?:most|least|fewest|highest|lowest|largest|smallest|maximum|minimum)\b", question, re.I):
        return None
    parsed = _parse(sql)
    if not isinstance(parsed, exp.Select) or not parsed.args.get("order") \
            or parsed.args.get("limit"):
        return None
    parsed.set("limit", exp.Limit(expression=exp.Literal(this="1", is_string=False)))
    try:
        return parsed.sql(dialect="sqlite")
    except Exception:
        return None


def _aggregate(name: str, value) -> Optional[exp.Expression]:
    classes = {"count": exp.Count, "sum": exp.Sum, "avg": exp.Avg,
               "min": exp.Min, "max": exp.Max}
    cls = classes.get(name)
    return cls(this=value) if cls is not None else None


def project_from_example(sql: str, example_cols: Sequence[str],
                         schema_info: Dict) -> Optional[str]:
    """Construct the exact projection described by the example's column names."""
    parsed = _parse(sql)
    if not isinstance(parsed, exp.Select) or not example_cols:
        return None
    tables = []
    for table in _tables(parsed):
        if table.name.lower() in schema_info.get("tables", {}):
            tables.append((table.alias or table.name, table.name.lower()))
    existing = list(parsed.expressions)

    def simple_column(name: str):
        # Reuse an existing reference when possible, including repeated targets.
        for expression in existing:
            value = expression.this if isinstance(expression, exp.Alias) else expression
            if isinstance(value, exp.Column) and value.name.lower() == name:
                return copy.deepcopy(expression)
        destinations = [(reference, table) for reference, table in tables
                        if name in schema_info["tables"][table]["columns"]]
        if len(destinations) != 1:
            return None
        reference, table = destinations[0]
        return exp.Column(
            this=exp.to_identifier(schema_info["tables"][table]["columns"][name]["name"]),
            table=exp.to_identifier(reference),
        )

    projection = []
    for target in example_cols:
        text = re.sub(r"\s+", " ", str(target)).strip()
        aggregate = re.fullmatch(
            r"(count|sum|avg|min|max)\(\s*(distinct\s+)?(.+?)\s*\)", text, re.I,
        )
        if aggregate:
            function, distinct, inner = aggregate.groups()
            inner = inner.strip()
            if inner == "*":
                value = exp.Star()
            else:
                name = inner.split(".")[-1].strip('`"[]').lower()
                value = simple_column(name)
                if value is None:
                    return None
                if isinstance(value, exp.Alias):
                    value = value.this
            if distinct:
                value = exp.Distinct(expressions=[value])
            expression = _aggregate(function.lower(), value)
            if expression is None:
                return None
            projection.append(expression)
            continue
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?", text):
            return None
        value = simple_column(text.split(".")[-1].lower())
        if value is None:
            return None
        projection.append(value)
    if not projection:
        return None
    query = copy.deepcopy(parsed)
    replacement = _parse("SELECT " + ", ".join(
        expression.sql(dialect="sqlite") for expression in projection
    ))
    if replacement is None:
        return None
    # Preserve aggregate aliases used by ORDER BY/HAVING (for example,
    # COUNT(*) AS enrollments) even though the example shows COUNT(*).
    final_expressions = list(replacement.expressions)
    for index, expression in enumerate(final_expressions):
        if index < len(existing) and isinstance(existing[index], exp.Alias) \
                and isinstance(existing[index].this, exp.AggFunc) \
                and isinstance(expression, exp.AggFunc):
            final_expressions[index] = exp.Alias(
                this=expression, alias=existing[index].alias,
            )
    query.set("expressions", final_expressions)
    try:
        candidate = query.sql(dialect="sqlite")
    except Exception:
        return None
    return candidate if candidate != sql else None
