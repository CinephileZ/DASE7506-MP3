"""Small predicate relaxations for case, prefix, and formatting mismatches."""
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


def _comparisons(parsed) -> List[exp.EQ]:
    out = []
    for node in parsed.walk():
        if not isinstance(node, exp.EQ):
            continue
        left, right = node.this, node.expression
        if isinstance(left, exp.Column) and isinstance(right, exp.Literal) \
                and right.args.get("is_string") and "%" not in str(right.this):
            out.append(node)
        elif isinstance(right, exp.Column) and isinstance(left, exp.Literal) \
                and left.args.get("is_string") and "%" not in str(left.this):
            out.append(node)
    return out


def loosen_string_predicates(sql: str) -> List[str]:
    """Replace string equality with LIKE using a few informative patterns."""
    parsed = _parse(sql)
    if parsed is None:
        return []
    comparisons = _comparisons(parsed)
    out = []
    for index, comparison in enumerate(comparisons):
        left, right = comparison.this, comparison.expression
        literal = right if isinstance(right, exp.Literal) else left
        value = str(literal.this)
        numeric = bool(re.fullmatch(r"[0-9]+(?:[.][0-9]+)?", value))
        patterns = [
            ("identity", value),
            ("prefix", value + "%"),
            ("contains", "%" + value + "%"),
            ("suffix", "%" + value),
        ] if numeric else [
            ("identity", value),
            ("contains", "%" + value + "%"),
            ("prefix", value + "%"),
            ("suffix", "%" + value),
        ]
        for _, pattern in patterns:
            updated = copy.deepcopy(parsed)
            target = _comparisons(updated)[index]
            target_left, target_right = target.this, target.expression
            column = target_left if isinstance(target_left, exp.Column) else target_right
            target.replace(exp.Like(
                this=copy.deepcopy(column),
                expression=exp.Literal(this=pattern, is_string=True),
            ))
            try:
                candidate = updated.sql(dialect="sqlite")
            except Exception:
                continue
            if candidate != sql and candidate not in out:
                out.append(candidate)
    return out


def question_phrase_variants(sql: str, question: str) -> List[str]:
    """Replace a short CONTAINS pattern by a longer phrase from the question."""
    parsed = _parse(sql)
    if parsed is None:
        return []
    likes = [node for node in parsed.walk()
             if isinstance(node, exp.Like) and isinstance(node.expression, exp.Literal)]
    question_words = re.findall(r"[A-Za-z0-9]+", question)
    lowered = [word.lower() for word in question_words]
    out = []
    for index, like in enumerate(likes):
        pattern = str(like.expression.this)
        token = pattern.strip("%").lower()
        if not token or " " in token:
            continue
        phrases = []
        for position, word in enumerate(lowered):
            if word != token:
                continue
            for size in (2, 3):
                if position + size <= len(question_words):
                    phrase = " ".join(question_words[position:position + size])
                    if phrase.lower() != token:
                        phrases.append(phrase)
        for phrase in phrases[:2]:
            query = copy.deepcopy(parsed)
            target = [node for node in query.walk()
                      if isinstance(node, exp.Like) and isinstance(node.expression, exp.Literal)][index]
            target.set("expression", exp.Literal(this=phrase, is_string=True))
            try:
                candidate = query.sql(dialect="sqlite")
            except Exception:
                continue
            if candidate != sql and candidate not in out:
                out.append(candidate)
    return out
