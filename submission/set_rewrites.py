"""Set-based rewrites for questions that exclude a group of entities."""
import copy
from typing import List, Optional

import sqlglot
from sqlglot import exp


def negative_except_variant(sql: str) -> Optional[str]:
    """Build ``all entities EXCEPT entities matching the positive condition``."""
    try:
        parsed = sqlglot.parse_one(sql, read="sqlite")
    except Exception:
        return None
    if not isinstance(parsed, exp.Select):
        return None
    if parsed.args.get("order") or parsed.args.get("limit"):
        return None

    inner = copy.deepcopy(parsed)
    changed = False
    for node in list(inner.walk()):
        if isinstance(node, exp.Not) and isinstance(node.this, (exp.Exists, exp.In)):
            node.replace(node.this)
            changed = True
        elif isinstance(node, exp.NEQ):
            node.replace(exp.EQ(
                this=copy.deepcopy(node.this),
                expression=copy.deepcopy(node.expression),
            ))
            changed = True
    if not changed:
        return None

    outer = copy.deepcopy(parsed)
    for select in (outer, inner):
        select.set("order", None)
        select.set("limit", None)
    outer.set("joins", [])
    outer.set("where", None)
    outer.set("group", None)
    outer.set("having", None)
    from_clause = outer.args.get("from")
    if from_clause is not None:
        from_clause.set("joins", [])
    try:
        return exp.Except(this=outer, expression=inner).sql(dialect="sqlite")
    except Exception:
        return None


def intersect_variants(sql: str) -> List[str]:
    """Split an IN list or a two-way conjunction into an INTERSECT query."""
    try:
        parsed = sqlglot.parse_one(sql, read="sqlite")
    except Exception:
        return []
    if not isinstance(parsed, exp.Select):
        return []
    where = parsed.args.get("where")
    if where is None:
        return []

    def cleaned(condition):
        query = copy.deepcopy(parsed)
        query.set("where", exp.Where(this=condition))
        query.set("group", None)
        query.set("having", None)
        query.set("order", None)
        query.set("limit", None)
        return query

    alternatives = None
    condition = where.this
    if isinstance(condition, exp.In) and len(condition.expressions) == 2:
        alternatives = [
            exp.EQ(this=copy.deepcopy(condition.this), expression=copy.deepcopy(item))
            for item in condition.expressions
        ]
    elif isinstance(condition, (exp.And, exp.Or)):
        alternatives = [copy.deepcopy(condition.this), copy.deepcopy(condition.expression)]
    if alternatives is None:
        return []
    try:
        return [exp.Intersect(
            this=cleaned(alternatives[0]), expression=cleaned(alternatives[1]),
        ).sql(dialect="sqlite")]
    except Exception:
        return []
