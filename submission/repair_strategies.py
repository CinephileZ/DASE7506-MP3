"""SQL repair strategies based on common error patterns."""
import sqlglot
from sqlglot import exp
from typing import Dict, List, Optional, Any
import re

try:  # repository-root layout
    from submission.schema_utils import (
        parse_schema, extract_tables_from_sql, extract_columns_from_sql,
        extract_joins_from_sql, extract_where_conditions, has_aggregate,
        has_distinct, find_missing_joins, suggest_join_fix,
        validate_column_names, check_aggregation_groupby, suggest_distinct_fix
    )
except ImportError:  # export layout (PYTHONPATH points at this directory)
    from schema_utils import (  # type: ignore
        parse_schema, extract_tables_from_sql, extract_columns_from_sql,
        extract_joins_from_sql, extract_where_conditions, has_aggregate,
        has_distinct, find_missing_joins, suggest_join_fix,
        validate_column_names, check_aggregation_groupby, suggest_distinct_fix
    )


class RepairStrategy:
    """Base class for repair strategies."""
    def __init__(self, name: str):
        self.name = name

    def can_apply(self, observation: Dict, schema_info: Dict, sql: str) -> bool:
        raise NotImplementedError

    def apply(self, observation: Dict, schema_info: Dict, sql: str) -> Optional[str]:
        raise NotImplementedError


class MissingJoinRepair(RepairStrategy):
    """Repair missing JOINs based on schema foreign keys."""
    def __init__(self):
        super().__init__("missing_join")

    def can_apply(self, observation: Dict, schema_info: Dict, sql: str) -> bool:
        missing = find_missing_joins(schema_info, sql)
        return len(missing) > 0

    def apply(self, observation: Dict, schema_info: Dict, sql: str) -> Optional[str]:
        return suggest_join_fix(schema_info, sql)


class MissingDistinctRepair(RepairStrategy):
    """Add DISTINCT when counting unique entities that might have duplicates."""
    def __init__(self):
        super().__init__("missing_distinct")

    def can_apply(self, observation: Dict, schema_info: Dict, sql: str) -> bool:
        # Check if it's a COUNT query without DISTINCT
        if "COUNT(" not in sql.upper() or "DISTINCT" in sql.upper():
            return False
        # Check if there's a JOIN that might cause duplicates
        if "JOIN" not in sql.upper():
            return False
        return True

    def apply(self, observation: Dict, schema_info: Dict, sql: str) -> Optional[str]:
        # Try to add DISTINCT to the primary key of the main table
        try:
            parsed = sqlglot.parse(sql, read="sqlite")[0]

            # Find the main table (first in FROM)
            from_clause = parsed.find(exp.From)
            if not from_clause:
                return None

            main_table = None
            if hasattr(from_clause.this, 'name'):
                main_table = from_clause.this.name.lower()

            if main_table and main_table in schema_info["tables"]:
                pk_cols = [c for c, info in schema_info["tables"][main_table]["columns"].items()
                          if info.get("pk")]
                if pk_cols:
                    pk = pk_cols[0]
                    # Replace COUNT(*) with COUNT(DISTINCT table.pk)
                    new_sql = re.sub(r'COUNT\s*\(\s*\*\s*\)', f'COUNT(DISTINCT {main_table}.{pk})', sql, flags=re.IGNORECASE)
                    return new_sql
        except Exception:
            pass
        return None


class WrongWhereRepair(RepairStrategy):
    """Fix incorrect WHERE conditions by matching against schema."""
    def __init__(self):
        super().__init__("wrong_where")

    def can_apply(self, observation: Dict, schema_info: Dict, sql: str) -> bool:
        # Check if execution failed with column error
        if observation.get("error"):
            error_msg = str(observation["error"]).lower()
            if "no such column" in error_msg or "unknown column" in error_msg:
                return True
        # Check if column validation fails
        errors = validate_column_names(schema_info, sql)
        return len(errors) > 0

    def apply(self, observation: Dict, schema_info: Dict, sql: str) -> Optional[str]:
        errors = validate_column_names(schema_info, sql)
        if not errors:
            return None

        # Try to fix column names by finding closest match
        try:
            parsed = sqlglot.parse(sql, read="sqlite")[0]

            for error in errors:
                bad_col = error["column"]
                table = error["table"]

                if table != "unknown" and table in schema_info["tables"]:
                    available = list(schema_info["tables"][table]["columns"].keys())
                    # Find closest match (simple substring)
                    for avail in available:
                        if bad_col in avail or avail in bad_col:
                            # Replace column name
                            new_sql = re.sub(
                                rf'\b{re.escape(bad_col)}\b',
                                avail,
                                sql
                            )
                            return new_sql
        except Exception:
            pass
        return None


class MissingGroupByRepair(RepairStrategy):
    """Add GROUP BY when using aggregates without grouping."""
    def __init__(self):
        super().__init__("missing_group_by")

    def can_apply(self, observation: Dict, schema_info: Dict, sql: str) -> bool:
        return check_aggregation_groupby(sql) == "missing_group_by"

    def apply(self, observation: Dict, schema_info: Dict, sql: str) -> Optional[str]:
        # Find non-aggregated columns in SELECT and add to GROUP BY
        try:
            parsed = sqlglot.parse(sql, read="sqlite")[0]
            select_exprs = []
            for node in parsed.walk():
                if isinstance(node, exp.Select):
                    for expr in node.expressions:
                        select_exprs.append(expr.sql())

            # Identify non-aggregate columns
            non_agg = []
            for expr in select_exprs:
                if not any(agg in expr.upper() for agg in ["COUNT", "SUM", "AVG", "MIN", "MAX"]):
                    # It's likely a column
                    non_agg.append(expr)

            if non_agg:
                group_by_str = ", ".join(non_agg)
                # Add GROUP BY in the right place - after WHERE, before ORDER BY/LIMIT
                # Use sqlglot to properly insert it
                from_clause = parsed.find(exp.From)
                if from_clause:
                    # Check if there's already a GROUP BY
                    group = parsed.find(exp.Group)
                    if not group:
                        # Build new query with GROUP BY
                        # This is complex with sqlglot - use string manipulation carefully
                        upper_sql = sql.upper()
                        # Find WHERE position
                        where_pos = upper_sql.find("WHERE")
                        order_pos = upper_sql.find("ORDER BY")
                        limit_pos = upper_sql.find("LIMIT")

                        insert_pos = -1
                        if where_pos != -1:
                            # Find end of WHERE clause
                            # Simple approach: insert before ORDER BY or LIMIT
                            if order_pos != -1:
                                insert_pos = order_pos
                            elif limit_pos != -1:
                                insert_pos = limit_pos
                            else:
                                insert_pos = len(sql)
                        else:
                            if order_pos != -1:
                                insert_pos = order_pos
                            elif limit_pos != -1:
                                insert_pos = limit_pos
                            else:
                                insert_pos = len(sql)

                        if insert_pos > 0:
                            return sql[:insert_pos] + f" GROUP BY {group_by_str}" + sql[insert_pos:]
        except Exception:
            pass
        return None


class JoinConditionRepair(RepairStrategy):
    """Fix incorrect JOIN conditions."""
    def __init__(self):
        super().__init__("join_condition")

    def can_apply(self, observation: Dict, schema_info: Dict, sql: str) -> bool:
        # Check if JOINs exist but might have wrong ON conditions
        joins = extract_joins_from_sql(sql)
        if not joins:
            return False

        # Check if execution failed
        if observation.get("error"):
            return True

        # Check if results don't match example
        if observation.get("matches_example") is False:
            return True

        return False

    def apply(self, observation: Dict, schema_info: Dict, sql: str) -> Optional[str]:
        joins = extract_joins_from_sql(sql)
        if not joins:
            return None

        # Try to fix JOIN conditions using schema foreign keys
        try:
            parsed = sqlglot.parse(sql, read="sqlite")[0]

            for join_node in parsed.walk():
                if isinstance(join_node, exp.Join):
                    join_table = join_node.this.name.lower() if hasattr(join_node.this, 'name') else ""

                    # Find matching foreign key
                    for fk in schema_info["foreign_keys"]:
                        if fk["to_table"] == join_table or fk["table"] == join_table:
                            # Build correct ON condition
                            from_table = fk["table"]
                            to_table = fk["to_table"]
                            from_col = fk["from"]
                            to_col = fk["to_column"]

                            # Create new ON condition
                            new_on = exp.EQ(
                                this=exp.Column(this=exp.Identifier(this=from_col), table=exp.Identifier(this=from_table)),
                                expression=exp.Column(this=exp.Identifier(this=to_col), table=exp.Identifier(this=to_table))
                            )
                            join_node.set("on", new_on)
                            return parsed.sql(dialect="sqlite")
        except Exception:
            pass
        return None


class SubqueryRepair(RepairStrategy):
    """Fix subquery issues (EXISTS vs IN, correlated vs uncorrelated)."""
    def __init__(self):
        super().__init__("subquery")

    def can_apply(self, observation: Dict, schema_info: Dict, sql: str) -> bool:
        # Check if subquery exists and execution failed
        if "SELECT" in sql[sql.upper().find("FROM"):].upper() and observation.get("error"):
            return True
        if observation.get("matches_example") is False and "IN (" in sql.upper():
            return True
        return False

    def apply(self, observation: Dict, schema_info: Dict, sql: str) -> Optional[str]:
        # Try converting IN to EXISTS or vice versa
        try:
            if "IN (" in sql.upper() and "NOT IN" not in sql.upper():
                # Try EXISTS
                new_sql = re.sub(
                    r'(\w+)\s+IN\s*\(\s*SELECT\s+.*?\)',
                    lambda m: f"EXISTS (SELECT 1 FROM {m.group(0)[m.group(0).upper().find('SELECT'):]})",
                    sql,
                    flags=re.IGNORECASE | re.DOTALL
                )
                return new_sql
        except Exception:
            pass
        return None


class HintBasedRepair(RepairStrategy):
    """Apply repair hints from the shared cache."""
    def __init__(self):
        super().__init__("hint_based")

    def can_apply(self, observation: Dict, schema_info: Dict, sql: str) -> bool:
        return "hints" in observation and observation["hints"]

    def apply(self, observation: Dict, schema_info: Dict, sql: str) -> Optional[str]:
        hints = observation.get("hints", [])
        if hints:
            # Try to fix and validate each hint
            for hint in hints:
                if hint.strip() != sql.strip():
                    # First try to fix common issues (like pluralization)
                    fixed = self._fix_hint(hint, schema_info)
                    if fixed:
                        # Validate the fixed hint
                        errors = validate_column_names(schema_info, fixed)
                        if not errors:
                            return fixed
                    # Also check original
                    errors = validate_column_names(schema_info, hint)
                    if not errors:
                        return hint
        return None

    def _fix_hint(self, hint: str, schema_info: Dict) -> Optional[str]:
        """Try to fix a hint that has column/table errors."""
        try:
            new_hint = hint

            # Fix 1: Check for table name issues in column references (pluralization)
            # e.g., "Cartoons.Channel" -> "Cartoon.Channel"
            for table_name in schema_info["tables"]:
                plural = table_name + "s"
                # Check if plural form is used as table prefix in column references
                pattern = rf'\b{re.escape(plural)}\.'
                if re.search(pattern, new_hint, re.IGNORECASE):
                    # Replace plural with singular in column references
                    new_hint = re.sub(pattern, table_name + '.', new_hint, flags=re.IGNORECASE)

            # Fix 2: Check for table name in FROM clause
            for table_name in schema_info["tables"]:
                plural = table_name + "s"
                if plural.lower() in new_hint.lower() and table_name.lower() not in new_hint.lower():
                    # Replace plural with singular
                    new_hint = re.sub(
                        rf'\b{re.escape(plural)}\b',
                        table_name,
                        new_hint,
                        flags=re.IGNORECASE
                    )

            # Validate the fixed hint
            errors = validate_column_names(schema_info, new_hint)
            if not errors:
                return new_hint
        except Exception:
            pass
        return None


class RetrievalBasedRepair(RepairStrategy):
    """Use similar training examples to guide repair."""
    def __init__(self):
        super().__init__("retrieval_based")

    def can_apply(self, observation: Dict, schema_info: Dict, sql: str) -> bool:
        return "retrieved" in observation and observation["retrieved"]

    def apply(self, observation: Dict, schema_info: Dict, sql: str) -> Optional[str]:
        retrieved = observation.get("retrieved", [])
        if not retrieved:
            return None

        # Look at retrieved examples' issue_sql and hints for patterns
        # This is a simplified version - in practice would do more sophisticated matching
        for ex in retrieved[:3]:
            if "issue_sql" in ex:
                # Could analyze differences between ex["issue_sql"] and its repair
                pass
        return None


def get_all_strategies() -> List[RepairStrategy]:
    """Get all repair strategies in priority order."""
    return [
        HintBasedRepair(),           # Highest priority - use shared hints
        MissingJoinRepair(),         # Most common error
        MissingDistinctRepair(),     # Second most common
        WrongWhereRepair(),          # Column errors
        MissingGroupByRepair(),      # Aggregation issues
        JoinConditionRepair(),       # Wrong join conditions
        SubqueryRepair(),            # Subquery issues
        RetrievalBasedRepair(),      # Use similar examples
    ]


def try_repair(observation: Dict, schema_info: Dict, sql: str, max_attempts: int = 3) -> List[str]:
    """Try multiple repair strategies and return candidate SQLs."""
    candidates = [sql]  # Original is first candidate
    strategies = get_all_strategies()

    for strategy in strategies:
        if strategy.can_apply(observation, schema_info, sql):
            fixed = strategy.apply(observation, schema_info, sql)
            if fixed and fixed not in candidates:
                candidates.append(fixed)
                if len(candidates) >= max_attempts + 1:
                    break

    return candidates