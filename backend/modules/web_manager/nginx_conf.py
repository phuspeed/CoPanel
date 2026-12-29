"""Minimal nginx config parser that keeps source offsets for in-place edits."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterator, List, Optional, Tuple


@dataclass
class Directive:
    name: str
    args: List[str] = field(default_factory=list)
    arg_spans: List[Tuple[int, int]] = field(default_factory=list)
    start: int = 0
    block: Optional[List["Directive"]] = None
    body_start: int = 0

    def children(self, name: str) -> List["Directive"]:
        return [d for d in self.block or [] if d.name == name]


def _tokens(text: str) -> Iterator[Tuple[str, str, int, int]]:
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
        elif ch == "#":
            end = text.find("\n", i)
            i = n if end < 0 else end
        elif ch in "{};":
            yield ch, ch, i, i + 1
            i += 1
        elif ch in "\"'":
            j = i + 1
            while j < n and text[j] != ch:
                j += 2 if text[j] == "\\" else 1
            yield "word", text[i + 1:j], i, min(j + 1, n)
            i = j + 1
        else:
            j = i
            while j < n and not text[j].isspace() and text[j] not in ";{}":
                if text.startswith("${", j):
                    close = text.find("}", j)
                    j = n if close < 0 else close + 1
                else:
                    j += 2 if text[j] == "\\" else 1
            yield "word", text[i:j], i, min(j, n)
            i = j


def parse(text: str) -> List[Directive]:
    """Parse ``text`` into a directive tree. Unbalanced input is tolerated."""
    root: List[Directive] = []
    stack: List[List[Directive]] = [root]
    words: List[Tuple[str, int, int]] = []
    for kind, value, start, end in _tokens(text):
        if kind == "word":
            words.append((value, start, end))
            continue
        if kind == "}":
            if len(stack) > 1:
                stack.pop()
            words = []
            continue
        if not words:
            if kind == "{":
                stack.append([])
            continue
        node = Directive(
            name=words[0][0],
            args=[w[0] for w in words[1:]],
            arg_spans=[(w[1], w[2]) for w in words[1:]],
            start=words[0][1],
        )
        stack[-1].append(node)
        if kind == "{":
            node.block = []
            node.body_start = end
            stack.append(node.block)
        words = []
    return root


def walk(nodes: List[Directive]) -> Iterator[Directive]:
    for node in nodes:
        yield node
        if node.block is not None:
            yield from walk(node.block)


def server_blocks(tree: List[Directive]) -> List[Directive]:
    return [d for d in walk(tree) if d.name == "server" and d.block is not None]


_SIZE_RE = re.compile(r"^(\d+)([kKmMgG]?)$")
_TIME_RE = re.compile(r"(\d+)(ms|[smhd]?)")


def parse_size(value: str) -> Optional[int]:
    """nginx size (``500M``) in bytes, or None when unparsable."""
    match = _SIZE_RE.fullmatch((value or "").strip())
    if not match:
        return None
    unit = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}[match.group(2).lower()]
    return int(match.group(1)) * unit


def parse_time(value: str) -> Optional[float]:
    """nginx time (``300``, ``5m``, ``1h 30m``) in seconds, or None."""
    text = (value or "").strip()
    if not text:
        return None
    units = {"ms": 0.001, "": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
    total, consumed = 0.0, 0
    for match in _TIME_RE.finditer(text):
        total += int(match.group(1)) * units[match.group(2)]
        consumed += len(match.group(0))
    return total if consumed == len(text.replace(" ", "")) else None
