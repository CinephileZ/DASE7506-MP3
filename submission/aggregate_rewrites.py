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


def global_aggregate_variant(sql: str) -> Optional[str]:
    """Remove JOIN/GROUP BY from an unrestricted scalar aggregate query."""
    parsed = _parse(sql)
    if not isinstance(parsed, exp.Select) or parsed.args.get("where"):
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


def count_variants(sql: str, schema_info: Dict, question: str) -> List[str]:
    """Count distinct entities named by the question instead of arbitrary rows."""
    parsed = _parse(sql)
    if not isinstance(parsed, exp.Select):
        return []
    counts = [node for node in parsed.walk() if isinstance(node, exp.Count)]
    if not counts:
        return []
    tables = []
    from_clause = parsed.args.get("from")
    if from_clause is not None and isinstance(from_clause.this, exp.Table):
        tables.append(from_clause.this)
    for join in parsed.args.get("joins") or []:
        if isinstance(join.this, exp.Table):
            tables.append(join.this)

    question_words = set(re.findall(r"[a-z]+", question.lower()))
    referenced = {column.name.lower() for column in parsed.walk()
                  if isinstance(column, exp.Column)}
    keys = []
    for table in tables:
        table_name = table.name.lower()
        if table_name not in schema_info.get("tables", {}):
            continue
        reference = table.alias or table.name
        table_words = set(table_name.split("_"))
        for column, info in schema_info["tables"][table_name]["columns"].items():
            is_key = info.get("pk") or column == "id" or column.endswith("_id")
            if not is_key:
                continue
            score = 2 * bool(info.get("pk")) + bool(column in referenced)
            stem = column[:-3] if column.endswith("_id") else column
            score += 4 * bool(stem and any(word.startswith(stem) for word in question_words))
            score += 2 * bool(table_words & question_words)
            keys.append((-score, table_name, reference, column, info["name"]))
    keys.sort()

    out = []
    for count_index, _ in enumerate(counts):
        current_count = counts[count_index].this
        generate_keys = bool(parsed.args.get("joins")) or not isinstance(current_count, exp.Star)
        for _, table_name, reference, column, original_name in keys[:4] if generate_keys else []:
            query = copy.deepcopy(parsed)
            target = [node for node in query.walk() if isinstance(node, exp.Count)][count_index]
            target.set("this", exp.Distinct(expressions=[exp.Column(
                this=exp.to_identifier(original_name), table=exp.to_identifier(reference),
            )]))
            try:
                candidate = query.sql(dialect="sqlite")
            except Exception:
                continue
            if candidate != sql and candidate not in out:
                out.append(candidate)
        # Also test the opposite DISTINCT decision on the existing expression.
        query = copy.deepcopy(parsed)
        target = [node for node in query.walk() if isinstance(node, exp.Count)][count_index]
        current = target.this
        if isinstance(current, exp.Distinct):
            target.set("this", exp.Star())
        elif not isinstance(current, exp.Star):
            target.set("this", exp.Distinct(expressions=[copy.deepcopy(current)]))
        else:
            continue
        try:
            candidate = query.sql(dialect="sqlite")
        except Exception:
            continue
        if candidate != sql and candidate not in out:
            out.append(candidate)
    return out[:5]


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


def count_column_distinct_variants(sql: str) -> List[str]:
    """Apply DISTINCT to an existing COUNT(column), without changing the column."""
    parsed = _parse(sql)
    if not isinstance(parsed, exp.Select) \
            or parsed.args.get("order") or parsed.args.get("limit"):
        return []
    counts = [node for node in parsed.walk()
              if isinstance(node, exp.Count)
              and not isinstance(node.this, (exp.Distinct, exp.Star))]
    out = []
    for index in range(len(counts)):
        query = copy.deepcopy(parsed)
        targets = [node for node in query.walk()
                   if isinstance(node, exp.Count)
                   and not isinstance(node.this, (exp.Distinct, exp.Star))]
        target = targets[index]
        target.set("this", exp.Distinct(expressions=[copy.deepcopy(target.this)]))
        try:
            candidate = query.sql(dialect="sqlite")
        except Exception:
            continue
        if candidate != sql and candidate not in out:
            out.append(candidate)
    return out


def _singular(word: str) -> str:
    if word.endswith("ies") and len(word) > 3:
        return word[:-3] + "y"
    if word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def semantic_count_variants(sql: str, schema_info: Dict, question: str) -> List[str]:
    """Use one COUNT(DISTINCT entity) candidate when the entity is explicit."""
    parsed = _parse(sql)
    if not isinstance(parsed, exp.Select) \
            or parsed.args.get("order") or parsed.args.get("limit"):
        return []
    counts = [node for node in parsed.walk() if isinstance(node, exp.Count)]
    if not counts:
        return []
    tables = []
    from_clause = parsed.args.get("from")
    if from_clause is not None and isinstance(from_clause.this, exp.Table):
        tables.append(from_clause.this)
    for join in parsed.args.get("joins") or []:
        if isinstance(join.this, exp.Table):
            tables.append(join.this)
    question_entities = {_singular(word) for word in re.findall(r"[a-z]+", question.lower())}

    choices = []
    for table in tables:
        table_name = table.name.lower()
        if table_name not in schema_info.get("tables", {}):
            continue
        reference = table.alias or table.name
        for column, info in schema_info["tables"][table_name]["columns"].items():
            stem = column[:-3] if column.endswith("_id") else column
            normalized = stem.replace("_", "")
            matching = {entity for entity in question_entities
                        if entity and entity == normalized}
            if not matching:
                continue
            score = 4 + 2 * bool(info.get("pk")) + 2 * bool(column.endswith("_id"))
            choices.append((-score, table_name, reference, column, info["name"]))
    if not choices:
        return []
    choices.sort()
    if len(choices) > 1 and choices[0][0] == choices[1][0]:
        return []

    out = []
    _, _, reference, _, original_name = choices[0]
    for index in range(len(counts)):
        query = copy.deepcopy(parsed)
        target = [node for node in query.walk() if isinstance(node, exp.Count)][index]
        current = target.this
        if isinstance(current, exp.Distinct) and len(current.expressions) == 1 \
                and isinstance(current.expressions[0], exp.Column) \
                and current.expressions[0].name.lower() == original_name.lower():
            continue
        target.set("this", exp.Distinct(expressions=[exp.Column(
            this=exp.to_identifier(original_name), table=exp.to_identifier(reference),
        )]))
        try:
            candidate = query.sql(dialect="sqlite")
        except Exception:
            continue
        if candidate != sql and candidate not in out:
            out.append(candidate)
    return out[:1]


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


def identifier_group_variant(sql: str, schema_info: Dict) -> Optional[str]:
    """Use the entity id alone for a top-N grouped query."""
    parsed = _parse(sql)
    if not isinstance(parsed, exp.Select) or not parsed.args.get("group") \
            or not parsed.args.get("order") or not parsed.args.get("limit"):
        return None
    tables = []
    from_clause = parsed.args.get("from")
    if from_clause is not None and isinstance(from_clause.this, exp.Table):
        tables.append(from_clause.this)
    for join in parsed.args.get("joins") or []:
        if isinstance(join.this, exp.Table):
            tables.append(join.this)
    aliases = {(table.alias or table.name).lower(): table.name.lower() for table in tables}
    for expression in parsed.expressions:
        value = expression.this if isinstance(expression, exp.Alias) else expression
        if not isinstance(value, exp.Column):
            continue
        table = aliases.get(value.table.lower()) if value.table else None
        name = value.name.lower()
        is_key = name == "id" or name.endswith("_id")
        if table in schema_info.get("tables", {}):
            column = schema_info["tables"][table]["columns"].get(name)
            is_key = is_key or bool(column and column.get("pk"))
        if not is_key:
            continue
        current = parsed.args["group"].expressions
        if len(current) == 1 and current[0].sql(dialect="sqlite") == value.sql(dialect="sqlite"):
            return None
        parsed.set("group", exp.Group(expressions=[copy.deepcopy(value)]))
        try:
            return parsed.sql(dialect="sqlite")
        except Exception:
            return None
    return None
    if parsed.args.get("order") or parsed.args.get("limit"):
        return None
    if not any(isinstance(node, exp.AggFunc) for node in parsed.walk()):
        return None
    if not parsed.args.get("joins") and not parsed.args.get("group"):
        return None
    parsed.set("joins", [])
    parsed.set("group", None)
    parsed.set("having", None)
    from_clause = parsed.args.get("from")
    if from_clause is not None:
        from_clause.set("joins", [])
    try:
        return parsed.sql(dialect="sqlite")
    except Exception:
        return None


def average_filter_variant(source_sql: str, draft_sql: str,
                           question: str) -> Optional[str]:
    """Filter rows above/below average using an AVG column from the draft."""
    if not re.search(r"\b(?:older|younger|greater|larger|smaller|higher|lower|above|below|over|under)\b(?:\s+\w+){0,3}\s+(?:the\s+)?average\b", question, re.I):
        return None
    source = _parse(source_sql)
    draft = _parse(draft_sql)
    if not isinstance(source, exp.Select) or draft is None or source.args.get("where"):
        return None
    average = next((node for node in draft.walk() if isinstance(node, exp.Avg)), None)
    if average is None:
        return None
    value = average.this
    if not isinstance(value, exp.Column):
        return None
    from_clause = source.args.get("from")
    if from_clause is None or not isinstance(from_clause.this, exp.Table):
        return None
    table = from_clause.this.alias or from_clause.this.name
    column = exp.column(value.name)
    subquery = exp.Select(expressions=[exp.Avg(this=copy.deepcopy(column))])
    subquery.set("from", exp.From(this=exp.to_table(table)))
    operator = exp.LT if re.search(r"\b(?:younger|smaller|lower|below|under)\b", question, re.I) else exp.GT
    comparison = operator(
        this=copy.deepcopy(column),
        expression=exp.Subquery(this=subquery),
    )
    source.set("where", exp.Where(this=comparison))
    try:
        return source.sql(dialect="sqlite")
    except Exception:
        return None
