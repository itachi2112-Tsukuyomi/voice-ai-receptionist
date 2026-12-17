"""Split a stream of LLM text into speakable sentences as early as possible."""

from __future__ import annotations

import re

# Sentence ends: . ! ? and the Devanagari danda । followed by whitespace.
_END = re.compile(r"(?<=[.!?।])\s+")
DEVANAGARI = re.compile(r"[\u0900-\u097F]")


class SentenceChunker:
    """Feed text deltas in, get complete sentences out.

    Very short fragments ("Ok.") are held back and joined to the next sentence,
    so the speech engine isn't called for a single word.
    """

    def __init__(self, min_chars: int = 12) -> None:
        self.min_chars = min_chars
        self._buf = ""

    def feed(self, delta: str) -> list[str]:
        self._buf += delta
        out: list[str] = []
        while True:
            m = _END.search(self._buf)
            if not m:
                break
            head, tail = self._buf[: m.start()].strip(), self._buf[m.end():]
            if len(head) < self.min_chars and tail.strip():
                # too short to speak on its own: keep it and look for the next boundary
                nxt = _END.search(tail)
                if not nxt:
                    break
                head = (head + " " + tail[: nxt.start()]).strip()
                tail = tail[nxt.end():]
            out.append(head)
            self._buf = tail
        return out

    def flush(self) -> list[str]:
        rest, self._buf = self._buf.strip(), ""
        return [rest] if rest else []


def is_hindi(text: str) -> bool:
    return bool(DEVANAGARI.search(text))
