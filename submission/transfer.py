"""Transfer structural SQL repairs learned from the training split.

Training queries and evaluation queries use disjoint schemas. A repair is
therefore transferred only when the draft has the same SQL skeleton as a
training draft; identifiers and literals are then aligned positionally.
"""
import copy
import difflib
import math
import re
from collections import Counter, defaultdict
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import sqlglot
from sqlglot import exp
from sqlglot.tokens import Tokenizer, TokenType


def _parse(sql: str):
    try:
        return sqlglot.parse_one(sql, read="sqlite")
    except Exception:
        return None


def _masked(sql: str):
    parsed = _parse(sql)
    if parsed is None:
        return None
    parsed = copy.deepcopy(parsed)
    for node in parsed.walk():
        if isinstance(node, exp.Identifier):
            node.set("this", "_")
            node.set("quoted", False)
        elif isinstance(node, exp.Literal):
            node.set("this", "0")
            node.set("is_string", False)
    try:
        return parsed.sql(dialect="sqlite")
    except Exception:
        return None


def skeleton(sql: str) -> Optional[str]:
    """Return a schema- and literal-independent representation of a query."""
    return _masked(sql)


def _aliases(parsed) -> set:
    return {
        node.alias.lower()
        for node in parsed.walk()
        if isinstance(node, exp.Table) and node.alias
    }


def transfer_sql(train_issue: str, train_gold: str, target_issue: str) -> Optional[str]:
    """Apply a training repair to a target draft with the same skeleton."""
    source = _parse(train_issue)
    target = _parse(target_issue)
    gold = _parse(train_gold)
    if source is None or target is None or gold is None:
        return None
    if skeleton(train_issue) != skeleton(target_issue):
        return None

    source_nodes = list(source.walk())
    target_nodes = list(target.walk())
    if len(source_nodes) != len(target_nodes):
        return None

    identifiers: Dict[str, str] = {}
    literals: Dict[Tuple[str, bool], Tuple[str, bool]] = {}
    for left, right in zip(source_nodes, target_nodes):
        if isinstance(left, exp.Identifier) and isinstance(right, exp.Identifier):
            key = str(left.name).lower()
            value = str(right.name)
            if key in identifiers and identifiers[key].lower() != value.lower():
                return None
            identifiers[key] = value
        elif isinstance(left, exp.Literal) and isinstance(right, exp.Literal):
            key = (str(left.this), bool(left.args.get("is_string")))
            value = (str(right.this), bool(right.args.get("is_string")))
            if key in literals and literals[key] != value:
                return None
            literals[key] = value

    # Aliases introduced by the gold query are safe to retain: their table
    # declaration is rewritten together with their column qualifiers.
    new_aliases = _aliases(gold) - _aliases(source)
    gold = copy.deepcopy(gold)
    for node in gold.walk():
        if isinstance(node, exp.Identifier):
            key = str(node.name).lower()
            if key in identifiers:
                node.set("this", identifiers[key])
            elif key not in new_aliases:
                return None
        elif isinstance(node, exp.Literal):
            key = (str(node.this), bool(node.args.get("is_string")))
            if key not in literals:
                return None
            value, is_string = literals[key]
            node.set("this", value)
            node.set("is_string", is_string)

    try:
        result = gold.sql(dialect="sqlite")
    except Exception:
        return None
    return result if result.strip() else None


def _tokens(sql: str):
    try:
        return Tokenizer().tokenize(sql)
    except Exception:
        return []


def _identifier_text(token) -> str:
    text = token.text
    if token.token_type == TokenType.IDENTIFIER and len(text) >= 2:
        return text[1:-1]
    return text


def _literal_value(token) -> Tuple[str, bool]:
    is_string = token.token_type == TokenType.STRING
    # sqlglot's token text already excludes the surrounding quotes.
    return token.text, is_string


def _masked_tokens(tokens) -> List[Tuple[str, str]]:
    masked = []
    for token in tokens:
        kind = token.token_type.name
        if token.token_type in (TokenType.VAR, TokenType.IDENTIFIER):
            masked.append(("VALUE", "identifier"))
        elif token.token_type in (TokenType.STRING, TokenType.NUMBER):
            masked.append(("VALUE", "literal"))
        else:
            masked.append((kind, token.text.upper()))
    return masked


def transfer_near_sql(train_issue: str, train_gold: str,
                      target_issue: str) -> Optional[str]:
    """Transfer a repair after aligning two similar token sequences."""
    source_tokens = _tokens(train_issue)
    target_tokens = _tokens(target_issue)
    source = _parse(train_issue)
    gold = _parse(train_gold)
    if not source_tokens or not target_tokens or source is None or gold is None:
        return None

    matcher = difflib.SequenceMatcher(
        None, _masked_tokens(source_tokens), _masked_tokens(target_tokens),
        autojunk=False,
    )
    identifiers: Dict[str, str] = {}
    literals: Dict[Tuple[str, bool], Tuple[str, bool]] = {}
    conflicts = set()
    for block in matcher.get_matching_blocks():
        for offset in range(block.size):
            left = source_tokens[block.a + offset]
            right = target_tokens[block.b + offset]
            if left.token_type != right.token_type:
                continue
            if left.token_type in (TokenType.VAR, TokenType.IDENTIFIER):
                key = _identifier_text(left).lower()
                value = _identifier_text(right)
                if key in identifiers and identifiers[key].lower() != value.lower():
                    conflicts.add(key)
                else:
                    identifiers[key] = value
            elif left.token_type in (TokenType.STRING, TokenType.NUMBER):
                key = _literal_value(left)
                value = _literal_value(right)
                if key in literals and literals[key] != value:
                    return None
                literals[key] = value
    for key in conflicts:
        identifiers.pop(key, None)

    # Fill unaligned literals by order. This is useful when the training and
    # target drafts differ by an entire predicate but share their constants.
    if not literals:
        source_literals = [
            token for token in source_tokens
            if token.token_type in (TokenType.STRING, TokenType.NUMBER)
        ]
        target_literals = [
            token for token in target_tokens
            if token.token_type in (TokenType.STRING, TokenType.NUMBER)
        ]
        if len(source_literals) == len(target_literals):
            for left, right in zip(source_literals, target_literals):
                literals[_literal_value(left)] = _literal_value(right)

    new_aliases = _aliases(gold) - _aliases(source)
    gold = copy.deepcopy(gold)
    for node in gold.walk():
        if isinstance(node, exp.Identifier):
            key = str(node.name).lower()
            if key in identifiers:
                node.set("this", identifiers[key])
            elif key not in new_aliases:
                return None
        elif isinstance(node, exp.Literal):
            key = (str(node.this), bool(node.args.get("is_string")))
            if key not in literals:
                return None
            value, is_string = literals[key]
            node.set("this", value)
            node.set("is_string", is_string)
    try:
        result = gold.sql(dialect="sqlite")
    except Exception:
        return None
    return result if result.strip() else None


def _words(text: str) -> List[str]:
    return re.findall(r"[a-z][a-z0-9_]*|\d+", text.lower())


class TrainingTransfer:
    """Skeleton index over training ``issue_sql -> gold_sql`` pairs."""

    def __init__(self, records: Iterable[Dict]):
        self.records = []
        self.index = defaultdict(list)
        bags = []
        for record in records:
            issue = record.get("issue_sql", "")
            gold = record.get("gold_sql", "")
            key = skeleton(issue)
            if not key or not gold:
                continue
            item = {
                "question": record.get("question", ""),
                "issue_sql": issue,
                "gold_sql": gold,
            }
            index = len(self.records)
            self.records.append(item)
            self.index[key].append(index)
            bags.append(Counter(_words(item["question"] + " " + issue)))
            item["masked_tokens"] = _masked_tokens(_tokens(issue))
        frequency = Counter(word for bag in bags for word in bag)
        n = max(len(bags), 1)
        self.idf = {
            word: math.log(1 + (n - count + 0.5) / (count + 0.5))
            for word, count in frequency.items()
        }
        self.bags = bags

    def _score(self, index: int, query_bag: Counter) -> float:
        bag = self.bags[index]
        return sum(
            self.idf.get(word, 0.0) * min(count, bag[word])
            for word, count in query_bag.items()
        )

    def candidates(self, issue_sql: str, question: str = "", limit: int = 6,
                   near: bool = True) -> List[str]:
        key = skeleton(issue_sql)
        if not key:
            return []
        query_bag = Counter(_words(question + " " + issue_sql))
        ranked = sorted(
            self.index.get(key, []),
            key=lambda index: (-self._score(index, query_bag), index),
        )
        out = []
        used = set()
        for index in ranked:
            record = self.records[index]
            candidate = transfer_sql(record["issue_sql"], record["gold_sql"], issue_sql)
            if candidate and candidate.strip() != issue_sql.strip() and candidate not in out:
                out.append(candidate)
                used.add(index)
                if len(out) >= limit:
                    return out

        if near and len(out) < limit:
            target_masked = _masked_tokens(_tokens(issue_sql))
            similar = []
            for index, record in enumerate(self.records):
                if index in used:
                    continue
                ratio = difflib.SequenceMatcher(
                    None, target_masked, record["masked_tokens"], autojunk=False,
                ).ratio()
                if ratio >= 0.62:
                    similar.append((ratio, self._score(index, query_bag), index))
            similar.sort(reverse=True)
            for _, _, index in similar[:50]:
                record = self.records[index]
                candidate = transfer_near_sql(
                    record["issue_sql"], record["gold_sql"], issue_sql,
                )
                if candidate and candidate.strip() != issue_sql.strip() and candidate not in out:
                    out.append(candidate)
                    if len(out) >= limit:
                        break
        return out
