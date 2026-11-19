"""SQL repair strategies based on common error patterns."""
import sqlglot
from sqlglot import exp
from typing import Dict, List, Optional, Any, Set, Tuple
import re
import difflib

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


# ---------------------------------------------------------------------------
# Helper functions for schema-aware fixing
# ---------------------------------------------------------------------------

def _get_table_variants(table_name: str) -> List[str]:
    """Generate common plural/singular variants of a table name."""
    variants = {table_name.lower()}
    lower = table_name.lower()
    
    if lower.endswith('y') and not lower.endswith(('ay', 'ey', 'iy', 'oy', 'uy')):
        variants.add(lower[:-1] + 'ies')
    elif lower.endswith('s') or lower.endswith('x') or lower.endswith('z') or lower.endswith('ch') or lower.endswith('sh'):
        variants.add(lower + 'es')
    elif lower.endswith('f') or lower.endswith('fe'):
        variants.add(lower[:-1] + 'ves')
    else:
        variants.add(lower + 's')
    
    if lower.endswith('ies'):
        variants.add(lower[:-3] + 'y')
    elif lower.endswith('es') and (lower.endswith(('ches', 'shes', 'xes', 'zes', 'ses'))):
        variants.add(lower[:-2])
    elif lower.endswith('ves'):
        variants.add(lower[:-3] + 'f')
        variants.add(lower[:-3] + 'fe')
    elif lower.endswith('s') and not lower.endswith('ss'):
        variants.add(lower[:-1])
    
    return list(variants)


def _find_best_table_match(name: str, schema_tables: Dict) -> Optional[str]:
    """Find the best matching table name using variants and fuzzy matching."""
    name_lower = name.lower()
    
    if name_lower in schema_tables:
        return name_lower
    
    for table in schema_tables:
        if name_lower in _get_table_variants(table):
            return table
    
    best_match = None
    best_score = 0
    for table in schema_tables:
        score = difflib.SequenceMatcher(None, name_lower, table).ratio()
        if score > best_score and score > 0.7:
            best_score = score
            best_match = table
    
    return best_match


def _find_best_column_match(col_name: str, table_name: str, schema_info: Dict) -> Optional[str]:
    """Find the best matching column name in a table."""
    if table_name not in schema_info["tables"]:
        return None
    
    available = list(schema_info["tables"][table_name]["columns"].keys())
    col_lower = col_name.lower()
    
    if col_lower in available:
        return col_lower
    
    for avail in available:
        if col_lower in avail or avail in col_lower:
            return avail
    
    best_match = None
    best_score = 0
    for avail in available:
        score = difflib.SequenceMatcher(None, col_lower, avail).ratio()
        if score > best_score and score > 0.7:
            best_score = score
            best_match = avail
    
    return best_match


def _fix_column_references(sql: str, schema_info: Dict, table_map: Dict[str, str]) -> str:
    """Fix column references in SQL using a table name mapping."""
    new_sql = sql
    for wrong, correct in table_map.items():
        pattern = rf'\b{re.escape(wrong)}\.'
        new_sql = re.sub(pattern, correct + '.', new_sql, flags=re.IGNORECASE)
        pattern = rf'\b{re.escape(wrong)}\b'
        new_sql = re.sub(pattern, correct, new_sql, flags=re.IGNORECASE)
    return new_sql


def _fix_all_column_names(sql: str, schema_info: Dict) -> str:
    """Fix all column names in SQL using schema-aware fuzzy matching."""
    new_sql = sql
    
    # Fix qualified column references: table.column
    for match in re.finditer(r'\b([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)', new_sql):
        table_ref = match.group(1)
        col_ref = match.group(2)
        
        actual_table = _find_best_table_match(table_ref, schema_info["tables"])
        if actual_table and actual_table in schema_info["tables"]:
            best_col = _find_best_column_match(col_ref, actual_table, schema_info)
            if best_col and best_col != col_ref:
                pattern = rf'\b{re.escape(table_ref)}\.{re.escape(col_ref)}\b'
                new_sql = re.sub(pattern, f'{actual_table}.{best_col}', new_sql, flags=re.IGNORECASE)
    
    return new_sql


# ---------------------------------------------------------------------------
# Repair Strategies
# ---------------------------------------------------------------------------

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
        if "COUNT(" not in sql.upper() or "DISTINCT" in sql.upper():
            return False
        if "JOIN" not in sql.upper():
            return False
        return True

    def apply(self, observation: Dict, schema_info: Dict, sql: str) -> Optional[str]:
        try:
            parsed = sqlglot.parse(sql, read="sqlite")[0]
            from_clause = parsed.find(exp.From)
            if not from_clause or not hasattr(from_clause.this, 'name'):
                return None
            main_table = from_clause.this.name.lower()
            if main_table in schema_info["tables"]:
                pk_cols = [c for c, info in schema_info["tables"][main_table]["columns"].items()
                          if info.get("pk")]
                if pk_cols:
                    pk = pk_cols[0]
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
        if observation.get("error"):
            error_msg = str(observation["error"]).lower()
            if "no such column" in error_msg or "unknown column" in error_msg:
                return True
        errors = validate_column_names(schema_info, sql)
        return len(errors) > 0

    def apply(self, observation: Dict, schema_info: Dict, sql: str) -> Optional[str]:
        errors = validate_column_names(schema_info, sql)
        if not errors:
            return None

        try:
            # First try: fix qualified column references (table.column)
            table_map = {}
            for error in errors:
                bad_table = error["table"]
                bad_col = error["column"]
                
                if bad_table != "unknown":
                    correct_table = _find_best_table_match(bad_table, schema_info["tables"])
                    if correct_table and correct_table != bad_table.lower():
                        table_map[bad_table] = correct_table
            
            if table_map:
                fixed = _fix_column_references(sql, schema_info, table_map)
                if fixed != sql:
                    new_errors = validate_column_names(schema_info, fixed)
                    if not new_errors:
                        return fixed
            
            # Second try: fix column names using fuzzy matching on all qualified refs
            fixed = _fix_all_column_names(sql, schema_info)
            if fixed != sql:
                new_errors = validate_column_names(schema_info, fixed)
                if not new_errors:
                    return fixed
            
            # Third try: fix unqualified columns
            query_tables = extract_tables_from_sql(sql)
            
            for error in errors:
                bad_col = error["column"]
                if error["table"] == "unknown":
                    for t in query_tables:
                        if t in schema_info["tables"]:
                            best_col = _find_best_column_match(bad_col, t, schema_info)
                            if best_col and best_col != bad_col:
                                new_sql = re.sub(rf'\b{re.escape(bad_col)}\b', best_col, sql)
                                new_errors = validate_column_names(schema_info, new_sql)
                                if not new_errors:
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
        try:
            parsed = sqlglot.parse(sql, read="sqlite")[0]
            select_exprs = []
            for node in parsed.walk():
                if isinstance(node, exp.Select):
                    for expr in node.expressions:
                        select_exprs.append(expr.sql())

            non_agg = []
            for expr in select_exprs:
                if not any(agg in expr.upper() for agg in ["COUNT", "SUM", "AVG", "MIN", "MAX"]):
                    non_agg.append(expr)

            if non_agg:
                group_by_str = ", ".join(non_agg)
                upper_sql = sql.upper()
                where_pos = upper_sql.find("WHERE")
                order_pos = upper_sql.find("ORDER BY")
                limit_pos = upper_sql.find("LIMIT")

                insert_pos = -1
                if where_pos != -1:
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
        joins = extract_joins_from_sql(sql)
        if not joins:
            return False
        if observation.get("error"):
            return True
        if observation.get("matches_example") is False:
            return True
        return False

    def apply(self, observation: Dict, schema_info: Dict, sql: str) -> Optional[str]:
        joins = extract_joins_from_sql(sql)
        if not joins:
            return None

        try:
            parsed = sqlglot.parse(sql, read="sqlite")[0]
            for join_node in parsed.walk():
                if isinstance(join_node, exp.Join):
                    join_table = join_node.this.name.lower() if hasattr(join_node.this, 'name') else ""
                    for fk in schema_info["foreign_keys"]:
                        if fk["to_table"] == join_table or fk["table"] == join_table:
                            from_table = fk["table"]
                            to_table = fk["to_table"]
                            from_col = fk["from"]
                            to_col = fk["to_column"]
                            new_on = exp.EQ(
                                this=exp.Column(this=exp.Identifier(this=from_col), table=exp.Identifier(this=from_table)),
                                expression=exp.Column(this=exp.Identifier(this=to_col), table=exp.Identifier(this=to_table))
                            )
                            join_node.set("on", new_on)
                            return parsed.sql(dialect="sqlite")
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
            for hint in hints:
                if hint.strip() != sql.strip():
                    fixed = self._fix_hint(hint, schema_info)
                    if fixed:
                        errors = validate_column_names(schema_info, fixed)
                        if not errors:
                            return fixed
                    errors = validate_column_names(schema_info, hint)
                    if not errors:
                        return hint
        return None

    def _fix_hint(self, hint: str, schema_info: Dict) -> Optional[str]:
        """Try to fix a hint that has column/table errors."""
        try:
            new_hint = hint
            schema_tables = schema_info["tables"]
            
            # Fix table names (pluralization, fuzzy matching)
            table_map = {}
            table_refs = set()
            
            # Find all table references in qualified columns
            for match in re.finditer(r'\b([A-Za-z_][A-Za-z0-9_]*)\.\w+', new_hint):
                table_refs.add(match.group(1))
            
            # Find table references in FROM/JOIN clauses
            for match in re.finditer(r'\b(?:FROM|JOIN)\s+([A-Za-z_][A-Za-z0-9_]*)', new_hint, re.IGNORECASE):
                table_refs.add(match.group(1))
            
            for ref in table_refs:
                best_match = _find_best_table_match(ref, schema_tables)
                if best_match and best_match != ref.lower():
                    table_map[ref] = best_match
            
            if table_map:
                new_hint = _fix_column_references(new_hint, schema_info, table_map)
            
            # Fix column names in qualified references
            new_hint = _fix_all_column_names(new_hint, schema_info)
            
            errors = validate_column_names(schema_info, new_hint)
            if not errors:
                return new_hint
            
            # If still has errors, try more aggressive fixes
            # Fix unqualified column references
            for error in errors:
                if error["table"] == "unknown" and error["column"] != "unknown":
                    bad_col = error["column"]
                    query_tables = extract_tables_from_sql(new_hint)
                    for t in query_tables:
                        if t in schema_info["tables"]:
                            best_col = _find_best_column_match(bad_col, t, schema_info)
                            if best_col and best_col != bad_col:
                                # Replace unqualified column
                                new_hint = re.sub(rf'\b{re.escape(bad_col)}\b', best_col, new_hint)
                                new_errors = validate_column_names(schema_info, new_hint)
                                if not new_errors:
                                    return new_hint
            
            # Last resort: try original hint as-is if it validates
            errors = validate_column_names(schema_info, hint)
            if not errors:
                return hint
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
        
        for ex in retrieved[:5]:
            if "gold_sql" in ex:
                gold = ex["gold_sql"]
                errors = validate_column_names(schema_info, gold)
                if not errors:
                    return gold
            
            if "issue_sql" in ex:
                candidate = ex["issue_sql"]
                errors = validate_column_names(schema_info, candidate)
                if not errors:
                    return candidate
        
        return None


def get_all_strategies() -> List[RepairStrategy]:
    """Get all repair strategies in priority order."""
    return [
        HintBasedRepair(),                # Highest priority - use shared hints
        MissingJoinRepair(),              # FK-based missing joins
        MissingDistinctRepair(),          # DISTINCT for COUNT with JOIN
        WrongWhereRepair(),               # Column errors
        MissingGroupByRepair(),           # Aggregation issues
        JoinConditionRepair(),            # Wrong join conditions
        RetrievalBasedRepair(),           # Use similar examples
        # QuestionGuidedJoinRepair disabled - adds wrong tables
        # SubqueryRepair disabled - generates broken SQL
    ]


def try_repair(observation: Dict, schema_info: Dict, sql: str, max_attempts: int = 3) -> List[str]:
    """Try multiple repair strategies and return candidate SQLs."""
    candidates = [sql]
    strategies = get_all_strategies()

    for strategy in strategies:
        if strategy.can_apply(observation, schema_info, sql):
            fixed = strategy.apply(observation, schema_info, sql)
            if fixed and fixed not in candidates:
                candidates.append(fixed)
                if len(candidates) >= max_attempts + 1:
                    break

    return candidates
