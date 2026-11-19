"""High-confidence SQL rewrites driven by the schema and public example."""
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


def _scope(node):
    parent = node.parent
    while parent is not None and not isinstance(parent, exp.Select):
        parent = parent.parent
    return parent


def _direct_tables(select: exp.Select) -> List[exp.Table]:
    tables = []
    from_clause = select.args.get("from")
    if from_clause is not None and isinstance(from_clause.this, exp.Table):
        tables.append(from_clause.this)
        for join in from_clause.args.get("joins") or []:
            if isinstance(join.this, exp.Table):
                tables.append(join.this)
    for join in select.args.get("joins") or []:
        if isinstance(join.this, exp.Table):
            tables.append(join.this)
    return tables


def relocate_invalid_columns(sql: str, schema_info: Dict) -> Optional[str]:
    """Move ``alias.column`` when the column exists in one other queried table.

    This handles aliases correctly, unlike fuzzy validation over raw SQL text.
    Only an exact column-name match with one unambiguous destination is used.
    """
    parsed = _parse(sql)
    if parsed is None:
        return None
    changed = False
    for select in list(parsed.walk()):
        if not isinstance(select, exp.Select):
            continue
        contexts = []
        for table in _direct_tables(select):
            table_name = table.name.lower()
            if table_name not in schema_info.get("tables", {}):
                continue
            reference = table.alias or table.name
            contexts.append((reference, table_name))
        if len(contexts) < 2:
            continue
        context_map = {reference.lower(): table_name for reference, table_name in contexts}
        for column in list(select.walk()):
            if not isinstance(column, exp.Column) or not column.table:
                continue
            if _scope(column) is not select:
                continue
            reference = column.table
            current_table = context_map.get(reference.lower())
            name = column.name.lower()
            if current_table is not None and name in schema_info["tables"][current_table]["columns"]:
                continue
            destinations = [
                (new_reference, table_name)
                for new_reference, table_name in contexts
                if table_name != current_table
                and name in schema_info["tables"][table_name]["columns"]
            ]
            if len(destinations) != 1:
                continue
            new_reference, table_name = destinations[0]
            column.set("table", exp.to_identifier(new_reference))
            column.set("this", exp.to_identifier(
                schema_info["tables"][table_name]["columns"][name]["name"]
            ))
            changed = True
    if not changed:
        return None
    try:
        return parsed.sql(dialect="sqlite")
    except Exception:
        return None


def qualify_ambiguous_columns(sql: str, schema_info: Dict) -> Optional[str]:
    """Qualify unambiguously named but multiply available columns in a JOIN."""
    parsed = _parse(sql)
    if parsed is None:
        return None
    changed = False
    for select in list(parsed.walk()):
        if not isinstance(select, exp.Select):
            continue
        contexts = []
        for table in _direct_tables(select):
            table_name = table.name.lower()
            if table_name in schema_info.get("tables", {}):
                contexts.append((table.alias or table.name, table_name))
        for column in list(select.walk()):
            if not isinstance(column, exp.Column) or column.table:
                continue
            if _scope(column) is not select:
                continue
            name = column.name.lower()
            destinations = [
                (reference, table_name)
                for reference, table_name in contexts
                if name in schema_info["tables"][table_name]["columns"]
            ]
            if len(destinations) < 2:
                continue
            reference, table_name = destinations[0]
            column.set("table", exp.to_identifier(reference))
            column.set("this", exp.to_identifier(
                schema_info["tables"][table_name]["columns"][name]["name"]
            ))
            changed = True
    if not changed:
        return None
    try:
        return parsed.sql(dialect="sqlite")
    except Exception:
        return None


def _norm(text) -> str:
    return re.sub(r"\s+", " ", str(text)).strip().lower()


def projection_signatures(sql: str) -> List[List[str]]:
    """Return qualified and unqualified names for each projection expression."""
    parsed = _parse(sql)
    if parsed is None:
        return []
    select = next((node for node in parsed.walk() if isinstance(node, exp.Select)), None)
    if select is None:
        return []
    signatures = []
    for expression in select.expressions:
        bare = expression.this if isinstance(expression, exp.Alias) else expression
        try:
            qualified = _norm(bare.sql(dialect="sqlite"))
            unqualified_expression = copy.deepcopy(bare)
            for column in unqualified_expression.walk():
                if isinstance(column, exp.Column):
                    column.set("table", None)
            unqualified = _norm(unqualified_expression.sql(dialect="sqlite"))
            signatures.append([qualified, unqualified])
        except Exception:
            signatures.append([])
    return signatures


def _bare_expression(expression) -> str:
    if isinstance(expression, exp.Alias):
        expression = expression.this
    if isinstance(expression, exp.Column):
        return _norm(expression.name)
    return ""


def complete_projection(sql: str, example_cols: Sequence[str],
                        schema_info: Dict) -> Optional[str]:
    """Add missing, named schema columns to a too-narrow top-level projection."""
    if not example_cols:
        return None
    parsed = _parse(sql)
    if parsed is None:
        return None
    select = next((node for node in parsed.walk() if isinstance(node, exp.Select)), None)
    if select is None or len(select.expressions) >= len(example_cols):
        return None

    expressions = list(select.expressions)
    contexts = []
    for table in _direct_tables(select):
        table_name = table.name.lower()
        if table_name in schema_info.get("tables", {}):
            contexts.append((table.alias or table.name, table_name))
    if not contexts:
        return None

    used = set()
    completed = []
    changed = False
    for wanted in example_cols:
        wanted_norm = _norm(wanted)
        found = None
        for index, expression in enumerate(expressions):
            if index in used:
                continue
            bare = _bare_expression(expression)
            text = _norm(expression.this.sql(dialect="sqlite")
                         if isinstance(expression, exp.Alias)
                         else expression.sql(dialect="sqlite"))
            alias = _norm(expression.alias) if isinstance(expression, exp.Alias) else ""
            if wanted_norm in (bare, text, alias):
                found = expression
                used.add(index)
                break
        if found is not None:
            completed.append(found)
            continue

        destinations = [
            (reference, table_name)
            for reference, table_name in contexts
            if wanted_norm in schema_info["tables"][table_name]["columns"]
        ]
        if len(destinations) != 1:
            return None
        reference, table_name = destinations[0]
        column_info = schema_info["tables"][table_name]["columns"][wanted_norm]
        completed.append(exp.Column(
            this=exp.to_identifier(column_info["name"]),
            table=exp.to_identifier(reference),
        ))
        changed = True

    if not changed:
        return None
    updated = copy.deepcopy(parsed)
    target = next((node for node in updated.walk() if isinstance(node, exp.Select)), None)
    if target is None:
        return None
    # Re-parse the small projection list to attach the expressions to the new tree.
    projection_sql = ", ".join(expression.sql(dialect="sqlite") for expression in completed)
    replacement = _parse(f"SELECT {projection_sql}")
    if replacement is None:
        return None
    target.set("expressions", list(replacement.expressions))
    try:
        return updated.sql(dialect="sqlite")
    except Exception:
        return None
