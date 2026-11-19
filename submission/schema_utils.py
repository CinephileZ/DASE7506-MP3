"""Schema analysis utilities for SQL repair."""
import sqlglot
from sqlglot import exp
from typing import Dict, List, Set, Tuple, Optional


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




