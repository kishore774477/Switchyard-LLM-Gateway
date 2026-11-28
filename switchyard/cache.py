"""Semantic cache with zero external dependencies.

Prompts are embedded with a feature-hashing vectoriser (word unigrams +
bigrams + character trigrams, sub-linear TF, L2-normalised). Two prompts that
mean nearly the same thing land close together, so "What's the capital of
France?" can hit the cache entry for "what is the capital of france".

Entries are stored *after* PII redaction, so the cache never holds secrets.
"""
from __future__ import annotations

import hashlib
import math
import re
import time
from collections import OrderedDict
from dataclasses import dataclass

DIM = 1024
_WORD = re.compile(r"[a-z0-9]+")
_STOP = {"the", "a", "an", "is", "are", "of", "to", "in", "and", "or", "what", "whats",
         "s", "me", "please", "can", "you", "i", "for", "on", "it", "do", "does"}


def _h(token: str) -> tuple[int, float]:
    d = hashlib.blake2b(token.encode(), digest_size=8).digest()
    n = int.from_bytes(d, "little")
    return n % DIM, (1.0 if (n >> 63) & 1 else -1.0)


def embed(text: str) -> dict[int, float]:
    words = [w for w in _WORD.findall(text.lower()) if w not in _STOP]
    feats: dict[str, float] = {}
    for w in words:
        feats[w] = feats.get(w, 0) + 1.0
    for a, b in zip(words, words[1:]):
        feats[f"{a}_{b}"] = feats.get(f"{a}_{b}", 0) + 0.7
    joined = " ".join(words)
    for i in range(len(joined) - 2):
        tri = "#" + joined[i:i + 3]
        feats[tri] = feats.get(tri, 0) + 0.15
    vec: dict[int, float] = {}
    for tok, tf in feats.items():
        idx, sign = _h(tok)
        vec[idx] = vec.get(idx, 0.0) + sign * (1 + math.log(tf))
    norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
    return {k: v / norm for k, v in vec.items()}


def cosine(a: dict[int, float], b: dict[int, float]) -> float:
    if len(a) > len(b):
        a, b = b, a
    return sum(v * b.get(k, 0.0) for k, v in a.items())


@dataclass
class CacheEntry:
    key_text: str
    vec: dict[int, float]
    scope: str
    response: str
    model: str
    created: float
    hits: int = 0


class SemanticCache:
    def __init__(self, similarity: float = 0.9, max_entries: int = 1000, ttl: float = 3600):
        self.similarity = similarity
        self.max_entries = max_entries
        self.ttl = ttl
        self.entries: OrderedDict[str, CacheEntry] = OrderedDict()
        self.lookups = 0
        self.hits = 0

    def lookup(self, text: str, scope: str) -> tuple[CacheEntry | None, float]:
        self.lookups += 1
        now = time.time()
        exact = hashlib.sha1(f"{scope}|{text}".encode()).hexdigest()
        if exact in self.entries and now - self.entries[exact].created < self.ttl:
            e = self.entries[exact]
            e.hits += 1
            self.hits += 1
            self.entries.move_to_end(exact)
            return e, 1.0
        q = embed(text)
        best, best_sim = None, 0.0
        for k, e in list(self.entries.items()):
            if now - e.created > self.ttl:
                del self.entries[k]
                continue
            if e.scope != scope:
                continue
            s = cosine(q, e.vec)
            if s > best_sim:
                best, best_sim = e, s
        if best and best_sim >= self.similarity:
            best.hits += 1
            self.hits += 1
            return best, best_sim
        return None, best_sim

    def store(self, text: str, scope: str, response: str, model: str) -> None:
        k = hashlib.sha1(f"{scope}|{text}".encode()).hexdigest()
        self.entries[k] = CacheEntry(text, embed(text), scope, response, model, time.time())
        self.entries.move_to_end(k)
        while len(self.entries) > self.max_entries:
            self.entries.popitem(last=False)

    def clear(self) -> None:
        self.entries.clear()
        self.lookups = self.hits = 0

    @property
    def hit_rate(self) -> float:
        return self.hits / self.lookups if self.lookups else 0.0
