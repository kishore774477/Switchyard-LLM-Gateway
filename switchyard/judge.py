"""Answer-quality judge used by the verify-then-release cascade.

A fast, free heuristic scorer (no extra LLM call). It rewards answers that
address the question, have the shape the intent calls for (a code block for
code, a number for math, enough depth for reasoning) and penalises hedging,
refusals and empty replies. Returns a score in [0, 1] plus the reasons.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

HEDGES = [
    "i'm not sure", "i am not sure", "i think", "might be", "possibly", "i don't know",
    "not certain", "hard to say", "i cannot", "i can't", "unable to", "as an ai",
    "i'm unable", "probably", "maybe",
]
_WORD = re.compile(r"[a-zA-Z]{4,}")
_STOP = {"what", "which", "that", "this", "with", "from", "have", "about", "into", "your",
         "would", "could", "should", "write", "explain", "please", "give", "tell", "make",
         "there", "their", "them", "then", "than", "when", "where", "does", "will"}


@dataclass
class Verdict:
    score: float
    passed: bool
    reasons: list[str]


def _content_words(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text)} - _STOP


def judge(prompt: str, answer: str, intent: str, threshold: float) -> Verdict:
    reasons: list[str] = []
    body = answer.split("\n— simulated")[0]          # ignore mock footer
    low = body.lower()
    words = len(body.split())
    score = 0.55

    if words < 4:
        return Verdict(0.05, False, ["empty or near-empty answer"])

    hedges = [h for h in HEDGES if h in low]
    if hedges:
        score -= min(0.12 * len(hedges), 0.36)
        reasons.append(f"hedging: {', '.join(hedges[:3])}")

    q = _content_words(prompt)
    if q:
        overlap = len(q & _content_words(body)) / len(q)
        score += 0.25 * min(overlap * 1.6, 1.0)
        reasons.append(f"topic overlap {overlap:.0%}")

    need = {"chat": 8, "summarize": 15, "creative": 25, "reasoning": 45, "code": 20, "math": 8}[intent]
    if words >= need:
        score += 0.1
    else:
        score -= 0.15
        reasons.append(f"too short for {intent} ({words} words)")

    if intent == "code":
        if "```" in body:
            score += 0.15
            reasons.append("has code block")
        else:
            score -= 0.25
            reasons.append("no code block")
    if intent == "math":
        if re.search(r"(?:=|answer|result)\s*[:is]*\s*-?\d", low):
            score += 0.15
            reasons.append("states a numeric result")
        else:
            score -= 0.2
            reasons.append("no explicit result")
    if intent in ("reasoning", "summarize") and re.search(r"^\s*(?:[-*•]|\d+\.)\s", body, re.M):
        score += 0.08
        reasons.append("structured")

    score = round(max(0.0, min(1.0, score)), 3)
    return Verdict(score, score >= threshold, reasons)
