"""Note extractors: find criterion evidence inside unstructured clinical notes.

Extractors only *locate* evidence and must return the literal excerpt they
relied on. The engine rejects any excerpt that does not appear verbatim in the
source note, so a model cannot invent evidence. Extractors never decide a
criterion; the deterministic evaluator does.
"""
from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass
from typing import Callable, Protocol

NEGATIONS = ("no ", "not ", "without ", "denies ", "deferred", "not performed", "declined", "unable to")


@dataclass
class Finding:
    found: bool
    excerpt: str | None
    extractor: str


class NoteExtractor(Protocol):
    name: str

    def find(self, text: str, criterion: str, keywords: list[str]) -> Finding: ...


def note_text(doc: dict) -> str:
    """Pull plain text out of a DocumentReference (inline base64 attachments)."""
    parts = []
    if doc.get("description"):
        parts.append(doc["description"])
    for c in doc.get("content", []):
        att = c.get("attachment", {})
        data = att.get("data")
        if data and att.get("contentType", "text/plain").startswith("text/"):
            parts.append(base64.b64decode(data).decode("utf-8", errors="replace"))
    return "\n".join(parts)


def _sentence_around(text: str, start: int, end: int) -> str:
    left = max(text.rfind(".", 0, start), text.rfind("\n", 0, start)) + 1
    right_candidates = [i for i in (text.find(".", end), text.find("\n", end)) if i != -1]
    right = min(right_candidates) + 1 if right_candidates else len(text)
    return text[left:right].strip()


class KeywordExtractor:
    """Default, dependency-free extractor with simple negation handling."""

    name = "keyword"

    def find(self, text: str, criterion: str, keywords: list[str]) -> Finding:
        lower = text.lower()
        for kw in keywords:
            for m in re.finditer(re.escape(kw.lower()), lower):
                sentence = _sentence_around(text, m.start(), m.end())
                prefix = lower[max(0, m.start() - 40): m.start()]
                tail = sentence.lower()
                if any(n in prefix for n in NEGATIONS) or any(n in tail for n in ("deferred", "not performed", "declined")):
                    continue
                return Finding(True, sentence, self.name)
        return Finding(False, None, self.name)


class LLMExtractor:
    """Adapter for any model the host already runs (local, Bedrock, Azure, ...).

    `complete(prompt) -> str` must return JSON: {"found": bool, "excerpt": str}.
    PHI never leaves the host unless the host's own `complete` sends it.
    """

    PROMPT = (
        "You are a clinical evidence locator. Decide whether the note below documents: "
        "{criterion}\nReturn JSON only: {{\"found\": true|false, \"excerpt\": \"<exact sentence copied "
        "from the note, or empty>\"}}. Copy the excerpt verbatim. Do not infer.\n\nNOTE:\n{text}"
    )

    def __init__(self, complete: Callable[[str], str], model_name: str = "host-llm"):
        self._complete = complete
        self.name = f"llm:{model_name}"

    def find(self, text: str, criterion: str, keywords: list[str]) -> Finding:
        raw = self._complete(self.PROMPT.format(criterion=criterion, text=text))
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return Finding(False, None, self.name)
        excerpt = (data.get("excerpt") or "").strip()
        # Grounding guard: evidence must exist verbatim in the source.
        if data.get("found") and excerpt and excerpt in text:
            return Finding(True, excerpt, self.name)
        return Finding(False, None, self.name)
