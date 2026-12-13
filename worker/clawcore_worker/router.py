"""Deterministic router: picks fast/heavy route and candidate tools from rules.

Replaceable: anything with `route(text, has_media) -> Route` works. A learned
classifier (Phase 7) must only ever *narrow or widen tool selection*; it cannot
authorize anything, since WRITE tools always go through approval.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass
class Route:
    name: str  # "fast" | "heavy"
    tools: list[str] = field(default_factory=list)
    reason: str = ""


TOOL_RULES: list[tuple[str, re.Pattern]] = [
    ("get_time", re.compile(r"\b(time|date|today|day is it|kitne baje|kya time|samay|tareekh)\b", re.I)),
    (
        "save_note",
        re.compile(r"\b(note( down)?|save (this|that|a note)|remember that|yaad rakh(na)?)\b", re.I),
    ),
    (
        "memory_search",
        re.compile(
            r"\b(recall|what did i|search (my )?(notes|memory)|my notes|did i (say|mention|save)|yaad hai)\b",
            re.I,
        ),
    ),
]
HEAVY = re.compile(r"```|\b(explain|analy[sz]e|compare|draft|write|plan|debug|summari[sz]e|why)\b", re.I)


class DeterministicRouter:
    def __init__(self, heavy_chars: int = 400):
        self.heavy_chars = heavy_chars

    def route(self, text: str, has_media: bool = False) -> Route:
        tools = [name for name, rx in TOOL_RULES if rx.search(text)]
        if len(text) > self.heavy_chars:
            return Route("heavy", tools, "long")
        if has_media:
            return Route("heavy", tools, "media")
        if HEAVY.search(text):
            return Route("heavy", tools, "keyword")
        return Route("fast", tools, "default")
