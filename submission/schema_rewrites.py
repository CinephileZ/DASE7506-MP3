"""Projection naming helpers used by the repair agent."""
import copy
import re
from typing import List

import sqlglot
from sqlglot import exp


def _parse(sql: str):
    try:
        return sqlglot.parse_one(sql, read="sqlite")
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
