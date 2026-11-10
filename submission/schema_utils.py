"""Schema analysis utilities for SQL repair."""
import sqlglot
from sqlglot import exp
from typing import Dict, List, Set, Tuple, Optional
import re


def parse_schema(schema: List[Dict]) -> Dict[str, Dict]:
    """Parse schema into a more usable format."""
    tables = {}
    foreign_keys = []

    for table_def in schema:
        table_name = table_def["name"]
        columns = {}
        for col in table_def["columns"]:
            columns[col["name"].lower()] = {
                "name": col["name"],
                "type": col["type"],
                "not_null": col.get("not_null", False),
                "pk": col.get("pk", 0) == 1
            }

        tables[table_name.lower()] = {
            "name": table_name,
            "columns": columns,
            "foreign_keys": []
        }

        for fk in table_def.get("foreign_keys", []):
            foreign_keys.append({
                "table": table_name.lower(),
                "from": fk["from"].lower(),
                "to_table": fk["table"].lower(),
                "to_column": fk["to"].lower()
            })
            tables[table_name.lower()]["foreign_keys"].append({
                "from": fk["from"].lower(),
                "to_table": fk["table"].lower(),
                "to_column": fk["to"].lower()
            })

    return {
        "tables": tables,
        "foreign_keys": foreign_keys
    }


def extract_tables_from_sql(sql: str) -> Set[str]:
    """Extract table names referenced in SQL."""
    tables = set()
    try:
        parsed = sqlglot.parse(sql, read="sqlite")
        for node in parsed[0].walk():
            if isinstance(node, exp.Table):
                tables.add(node.name.lower())
    except Exception:
        pass
    return tables


def extract_columns_from_sql(sql: str) -> List[Tuple[str, str]]:
    """Extract column references (table.column) from SQL."""
    columns = []
    try:
        parsed = sqlglot.parse(sql, read="sqlite")
        for node in parsed[0].walk():
            if isinstance(node, exp.Column):
                table = node.table.lower() if node.table else ""
                col = node.name.lower()
                columns.append((table, col))
    except Exception:
        pass
    return columns


def extract_joins_from_sql(sql: str) -> List[Dict]:
    """Extract JOIN clauses from SQL."""
    joins = []
    try:
        parsed = sqlglot.parse(sql, read="sqlite")
        for node in parsed[0].walk():
            if isinstance(node, exp.Join):
                table = node.this.name.lower() if hasattr(node.this, 'name') else ""
                on_condition = node.args.get("on")
                on_sql = on_condition.sql() if on_condition else ""
                joins.append({
                    "table": table,
                    "on": on_sql,
                    "kind": node.args.get("kind", "INNER")
                })
    except Exception:
        pass
    return joins


def extract_where_conditions(sql: str) -> List[str]:
    """Extract WHERE conditions from SQL."""
    conditions = []
    try:
        parsed = sqlglot.parse(sql, read="sqlite")
        for node in parsed[0].walk():
            if isinstance(node, exp.Where):
                conditions.append(node.this.sql())
    except Exception:
        pass
    return conditions


def extract_group_by(sql: str) -> List[str]:
    """Extract GROUP BY columns from SQL."""
    group_by = []
    try:
        parsed = sqlglot.parse(sql, read="sqlite")
        for node in parsed[0].walk():
            if isinstance(node, exp.Group):
                for expr in node.expressions:
                    group_by.append(expr.sql())
    except Exception:
        pass
    return group_by


def has_aggregate(sql: str) -> bool:
    """Check if SQL uses aggregate functions."""
    aggregates = {"COUNT", "SUM", "AVG", "MIN", "MAX", "TOTAL"}
    try:
        parsed = sqlglot.parse(sql, read="sqlite")
        for node in parsed[0].walk():
            if isinstance(node, exp.AggFunc):
                return True
            if hasattr(node, 'key') and node.key.upper() in aggregates:
                return True
    except Exception:
        pass
    return False


def has_distinct(sql: str) -> bool:
    """Check if SQL uses DISTINCT."""
    try:
        parsed = sqlglot.parse(sql, read="sqlite")
        for node in parsed[0].walk():
            if isinstance(node, exp.Distinct):
                return True
    except Exception:
        pass
    return False


def find_missing_joins(schema_info: Dict, sql: str) -> List[Dict]:
    """Find potentially missing JOINs based on schema foreign keys."""
    query_tables = extract_tables_from_sql(sql)
    query_columns = extract_columns_from_sql(sql)

    # Get all columns referenced
    referenced_columns = set()
    for table, col in query_columns:
        if table:
            referenced_columns.add((table, col))
        else:
            # Unqualified column - could belong to any query table
            for t in query_tables:
                referenced_columns.add((t, col))

    missing_joins = []

    # Check if any foreign key relationships are not joined
    for fk in schema_info["foreign_keys"]:
        from_table = fk["table"]
        to_table = fk["to_table"]

        # If both tables are referenced but not joined
        if from_table in query_tables and to_table in query_tables:
            # Check if there's already a JOIN between them
            joins = extract_joins_from_sql(sql)
            has_join = False
            for j in joins:
                if (j["table"] == to_table and from_table in query_tables) or \
                   (j["table"] == from_table and to_table in query_tables):
                    has_join = True
                    break

            if not has_join:
                missing_joins.append({
                    "from_table": from_table,
                    "to_table": to_table,
                    "from_column": fk["from"],
                    "to_column": fk["to_column"]
                })

    return missing_joins


def suggest_join_fix(schema_info: Dict, sql: str) -> Optional[str]:
    """Suggest a JOIN fix for missing joins."""
    missing = find_missing_joins(schema_info, sql)
    if not missing:
        return None

    # Try to add the first missing join
    mj = missing[0]
    try:
        parsed = sqlglot.parse(sql, read="sqlite")[0]

        # Find the FROM clause
        from_clause = parsed.find(exp.From)
        if from_clause:
            from_table = from_clause.this
            if hasattr(from_table, 'name') and from_table.name.lower() == mj["from_table"]:
                # Add JOIN after FROM
                join = exp.Join(
                    this=exp.Table(this=exp.Identifier(this=mj["to_table"])),
                    kind="INNER",
                    on=exp.EQ(
                        this=exp.Column(this=exp.Identifier(this=mj["from_column"]), table=exp.Identifier(this=mj["from_table"])),
                        expression=exp.Column(this=exp.Identifier(this=mj["to_column"]), table=exp.Identifier(this=mj["to_table"]))
                    )
                )
                from_clause.set("joins", from_clause.args.get("joins", []) + [join])
                return parsed.sql(dialect="sqlite")
    except Exception:
        pass
    return None


def validate_column_names(schema_info: Dict, sql: str) -> List[Dict]:
    """Validate column names against schema."""
    errors = []
    query_tables = extract_tables_from_sql(sql)
    query_columns = extract_columns_from_sql(sql)

    for table, col in query_columns:
        if table and table in schema_info["tables"]:
            table_info = schema_info["tables"][table]
            if col not in table_info["columns"]:
                errors.append({
                    "table": table,
                    "column": col,
                    "error": "unknown_column",
                    "available": list(table_info["columns"].keys())
                })
        elif table and table not in schema_info["tables"]:
            # Table reference in column doesn't match any schema table
            # Check if it's a pluralization issue
            errors.append({
                "table": table,
                "column": col,
                "error": "unknown_table",
                "available": list(schema_info["tables"].keys())
            })
        elif not table and query_tables:
            # Unqualified column - check all query tables
            found = False
            for t in query_tables:
                if t in schema_info["tables"] and col in schema_info["tables"][t]["columns"]:
                    found = True
                    break
            if not found:
                errors.append({
                    "table": "unknown",
                    "column": col,
                    "error": "ambiguous_column",
                    "available": {}
                })

    return errors


def check_aggregation_groupby(sql: str) -> Optional[str]:
    """Check if aggregates are used without proper GROUP BY."""
    if not has_aggregate(sql):
        return None

    group_by_cols = extract_group_by(sql)
    select_cols = []

    try:
        parsed = sqlglot.parse(sql, read="sqlite")[0]
        for node in parsed.walk():
            if isinstance(node, exp.Select):
                for expr in node.expressions:
                    select_cols.append(expr.sql())
    except Exception:
        pass

    # Check if non-aggregated columns in SELECT are in GROUP BY
    has_non_agg_in_select = False
    for col in select_cols:
        # Simple heuristic: if it looks like a column (not aggregate)
        if not any(agg in col.upper() for agg in ["COUNT", "SUM", "AVG", "MIN", "MAX"]):
            if col not in group_by_cols:
                has_non_agg_in_select = True
                break

    if has_non_agg_in_select and not group_by_cols:
        return "missing_group_by"

    return None


def suggest_distinct_fix(sql: str) -> Optional[str]:
    """Suggest adding DISTINCT if counting unique entities."""
    # Check if it's a COUNT query without DISTINCT
    if "COUNT(" in sql.upper() and "DISTINCT" not in sql.upper():
        # Check if it's counting rows from a JOIN that might produce duplicates
        if "JOIN" in sql.upper():
            try:
                parsed = sqlglot.parse(sql, read="sqlite")[0]
                # Add DISTINCT to COUNT
                for node in parsed.walk():
                    if isinstance(node, exp.Count) and isinstance(node.this, exp.Star):
                        # COUNT(*) -> COUNT(DISTINCT *)
                        # Actually we need to identify the primary key column
                        return sql.replace("COUNT(*)", "COUNT(DISTINCT *)").replace("COUNT ( * )", "COUNT(DISTINCT *)")
            except Exception:
                pass
    return None