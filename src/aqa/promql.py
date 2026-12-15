"""Split a rule expression into set operations and threshold comparisons.

This is not a full PromQL parser. It finds the top-level structure the backtest needs:

* ``and``, ``or`` and ``unless`` (with ``on(...)`` / ``ignoring(...)``), respecting precedence;
* in each leaf, a top-level comparison against a number literal (``<vector> > 0.05``).

Anything else is an opaque leaf: the backtest queries it whole and treats "returns a sample"
as "condition true", so ``for`` and ``keep_firing_for`` can still be swept. See ADR 0002.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

NUMBER_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
COMPARISONS = (">=", "<=", "==", "!=", ">", "<")
FLIP = {">": "<", "<": ">", ">=": "<=", "<=": ">=", "==": "==", "!=": "!="}


class PromQLSplitError(ValueError):
    pass


@dataclass
class Leaf:
    text: str
    span: tuple[int, int]
    lhs: str | None = None  # the vector side of a threshold comparison
    op: str | None = None  # normalised so the vector is on the left
    threshold: float | None = None
    threshold_span: tuple[int, int] | None = None

    @property
    def thresholded(self) -> bool:
        return self.threshold is not None

    def query(self) -> str:
        return self.lhs if self.thresholded else self.text


@dataclass
class SetOp:
    op: str  # and | or | unless
    left: Node
    right: Node
    on: tuple[str, ...] | None = None
    ignoring: tuple[str, ...] | None = None


Node = Leaf | SetOp


def _scan(expr: str):
    """Yield (index, char, depth) for characters outside string literals."""
    depth = 0
    i = 0
    n = len(expr)
    while i < n:
        c = expr[i]
        if c in "\"'`":
            j = i + 1
            while j < n and expr[j] != c:
                j += 2 if expr[j] == "\\" and c != "`" else 1
            i = j + 1
            continue
        if c == "#":  # comment to end of line
            while i < n and expr[i] != "\n":
                i += 1
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth < 0:
                raise PromQLSplitError("unbalanced brackets")
        yield i, c, depth
        i += 1
    if depth != 0:
        raise PromQLSplitError("unbalanced brackets")


def _strip(expr: str, start: int, end: int) -> tuple[int, int]:
    while start < end and expr[start].isspace():
        start += 1
    while end > start and expr[end - 1].isspace():
        end -= 1
    return start, end


def _wrapped(expr: str, start: int, end: int) -> bool:
    """True when expr[start:end] is one parenthesised group."""
    if expr[start] != "(" or expr[end - 1] != ")":
        return False
    for i, c, depth in _scan(expr[start:end]):
        if depth == 0 and c == ")" and i != end - start - 1:
            return False
    return True


def _is_word(expr: str, i: int, word: str) -> bool:
    if not expr.startswith(word, i):
        return False
    before = expr[i - 1] if i > 0 else " "
    after = expr[i + len(word)] if i + len(word) < len(expr) else " "
    ident = lambda ch: ch.isalnum() or ch in "_:."  # noqa: E731
    return not ident(before) and not ident(after)


def _top_level_words(
    expr: str, start: int, end: int, words: tuple[str, ...]
) -> list[tuple[int, str]]:
    hits = []
    segment = expr[start:end]
    for i, c, depth in _scan(segment):
        if depth != 0 or not c.isalpha():
            continue
        for w in words:
            if _is_word(segment, i, w):
                hits.append((start + i, w))
    return hits


def _modifier(expr: str, pos: int, end: int) -> tuple[str | None, tuple[str, ...] | None, int]:
    m = re.compile(r"\s*(on|ignoring)\s*\(([^)]*)\)").match(expr, pos, end)
    if not m:
        return None, None, pos
    labels = tuple(x.strip() for x in m.group(2).split(",") if x.strip())
    return m.group(1), labels, m.end()


def parse(expr: str) -> Node:
    return _parse(expr, 0, len(expr))


def _parse(expr: str, start: int, end: int) -> Node:
    start, end = _strip(expr, start, end)
    if start >= end:
        raise PromQLSplitError("empty expression")
    if _wrapped(expr, start, end):
        return _parse(expr, start + 1, end - 1)
    for words in (("or",), ("and", "unless")):
        hits = _top_level_words(expr, start, end, words)
        if hits:
            pos, word = hits[-1]  # left-associative: split at the last one
            kind, labels, right_start = _modifier(expr, pos + len(word), end)
            return SetOp(
                op=word,
                left=_parse(expr, start, pos),
                right=_parse(expr, right_start, end),
                on=labels if kind == "on" else None,
                ignoring=labels if kind == "ignoring" else None,
            )
    return _leaf(expr, start, end)


def _leaf(expr: str, start: int, end: int) -> Leaf:
    text = expr[start:end]
    found = []
    for i, c, depth in _scan(text):
        if depth != 0 or c not in "<>=!":
            continue
        two = text[i : i + 2]
        if two in COMPARISONS:
            found.append((i, two))
        elif c in "<>" and (i == 0 or text[i - 1] not in "<>=!"):
            found.append((i, c))
    # Drop the second half of two-character operators found twice.
    ops = []
    for i, op in found:
        if ops and ops[-1][0] + len(ops[-1][1]) > i:
            continue
        ops.append((i, op))
    leaf = Leaf(text=text, span=(start, end))
    if len(ops) != 1:
        return leaf
    i, op = ops[0]
    left = text[:i]
    right_start = i + len(op)
    right = text[right_start:]
    if re.match(r"\s*bool\b", right):
        return leaf  # a bool comparison returns 0/1; it does not filter
    if re.match(r"\s*(on|ignoring|group_left|group_right)\b", right):
        return leaf
    lnum, rnum = left.strip(), right.strip()
    if NUMBER_RE.match(rnum) and not NUMBER_RE.match(lnum):
        offset = right_start + (len(right) - len(right.lstrip()))
        leaf.lhs, leaf.op, leaf.threshold = lnum, op, float(rnum)
        leaf.threshold_span = (start + offset, start + offset + len(rnum))
    elif NUMBER_RE.match(lnum) and not NUMBER_RE.match(rnum):
        offset = len(left) - len(left.lstrip())
        leaf.lhs, leaf.op, leaf.threshold = rnum, FLIP[op], float(lnum)
        leaf.threshold_span = (start + offset, start + offset + len(lnum))
    return leaf


def leaves(node: Node) -> list[Leaf]:
    if isinstance(node, Leaf):
        return [node]
    return leaves(node.left) + leaves(node.right)


def format_number(value: float) -> str:
    """Short, exact-enough literal for a rule file."""
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return f"{value:.4g}" if abs(value) >= 1e-3 else f"{value:.3g}"


def replace_threshold(expr: str, leaf: Leaf, value: float) -> str:
    if leaf.threshold_span is None:
        raise PromQLSplitError("leaf has no threshold literal")
    a, b = leaf.threshold_span
    return expr[:a] + format_number(value) + expr[b:]


def compare(op: str, value: float, threshold: float) -> bool:
    if op == ">":
        return value > threshold
    if op == ">=":
        return value >= threshold
    if op == "<":
        return value < threshold
    if op == "<=":
        return value <= threshold
    if op == "==":
        return value == threshold
    return value != threshold
