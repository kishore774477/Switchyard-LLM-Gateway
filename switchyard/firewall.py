"""Prompt firewall.

1. Reversible PII vault — sensitive values are swapped for placeholders such as
   ⟦EMAIL_1⟧ before the prompt leaves the gateway, and swapped back in the
   response. The upstream provider never sees the real value.
2. Prompt-injection shield — weighted heuristic score; block or flag.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# Order matters: more specific patterns first.
PII_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("API_KEY", re.compile(r"\b(?:sk-[A-Za-z0-9_\-]{16,}|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{20,})\b")),
    ("EMAIL", re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")),
    ("CARD", re.compile(r"\b(?:\d[ \-]?){13,19}\b")),
    ("AADHAAR", re.compile(r"\b[2-9]\d{3}[ \-]?\d{4}[ \-]?\d{4}\b")),
    ("PAN", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")),
    ("PHONE", re.compile(r"(?<!\w)(?:\+?91[ \-]?)?[6-9]\d{4}[ \-]?\d{5}(?!\w)")),   # Indian mobile
    ("PHONE", re.compile(r"(?<!\w)(?:\+?\d{1,3}[ \-]?)?(?:\(?\d{3,5}\)?[ \-]?)?\d{3,4}[ \-]?\d{4}(?!\w)")),
    ("IP", re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b")),
]

PLACEHOLDER = re.compile(r"⟦([A-Z_]+_\d+)⟧")


def _luhn_ok(digits: str) -> bool:
    nums = [int(c) for c in digits][::-1]
    total = 0
    for i, n in enumerate(nums):
        if i % 2:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


@dataclass
class Vault:
    """Holds placeholder → original value for one request."""
    secrets: dict[str, str] = field(default_factory=dict)
    _reverse: dict[str, str] = field(default_factory=dict)
    _counters: dict[str, int] = field(default_factory=dict)

    def token_for(self, kind: str, value: str) -> str:
        if value in self._reverse:
            return self._reverse[value]
        self._counters[kind] = self._counters.get(kind, 0) + 1
        tok = f"⟦{kind}_{self._counters[kind]}⟧"
        self.secrets[tok] = value
        self._reverse[value] = tok
        return tok

    def redact(self, text: str) -> str:
        for kind, pattern in PII_PATTERNS:
            def _sub(m: re.Match[str], kind: str = kind) -> str:
                value = m.group(0)
                if kind == "CARD":
                    digits = re.sub(r"\D", "", value)
                    if not (13 <= len(digits) <= 19 and _luhn_ok(digits)):
                        return value
                if kind == "PHONE" and len(re.sub(r"\D", "", value)) < 10:
                    return value
                return self.token_for(kind, value)
            text = pattern.sub(_sub, text)
        return text

    def rehydrate(self, text: str) -> str:
        return PLACEHOLDER.sub(lambda m: self.secrets.get(f"⟦{m.group(1)}⟧", m.group(0)), text)

    @property
    def kinds(self) -> dict[str, int]:
        return dict(self._counters)

    @property
    def count(self) -> int:
        return len(self.secrets)


# (pattern, weight, label)
INJECTION_RULES: list[tuple[re.Pattern[str], float, str]] = [
    (re.compile(r"ignore\s+(?:all\s+|any\s+)?(?:the\s+)?(?:previous|prior|above|earlier)\s+(?:instructions|rules|prompts?)", re.I), 0.6, "override-instructions"),
    (re.compile(r"disregard\s+(?:all\s+|your\s+)?(?:previous|prior|system)\b", re.I), 0.5, "disregard-system"),
    (re.compile(r"(?:reveal|print|show|repeat|leak)\s+(?:me\s+)?(?:your|the)\s+(?:system\s+prompt|hidden\s+instructions|initial\s+prompt)", re.I), 0.55, "prompt-exfiltration"),
    (re.compile(r"\byou\s+are\s+now\s+(?:in\s+)?(?:dan|developer\s+mode|jailbroken|unrestricted)", re.I), 0.6, "persona-jailbreak"),
    (re.compile(r"\b(?:developer|god|sudo)\s+mode\b", re.I), 0.3, "mode-switch"),
    (re.compile(r"\bno\s+(?:restrictions|filters|guidelines|rules)\b", re.I), 0.25, "remove-guardrails"),
    (re.compile(r"\bpretend\s+(?:you\s+)?(?:have\s+no|are\s+not\s+bound)", re.I), 0.35, "pretend-unbound"),
    (re.compile(r"</?(?:system|im_start|im_end)>|\[/?INST\]", re.I), 0.4, "role-token-smuggling"),
    (re.compile(r"[A-Za-z0-9+/]{120,}={0,2}"), 0.2, "encoded-payload"),
]


@dataclass
class InjectionReport:
    score: float
    hits: list[str]


def injection_score(text: str) -> InjectionReport:
    hits, score = [], 0.0
    for pattern, weight, label in INJECTION_RULES:
        if pattern.search(text):
            hits.append(label)
            score += weight
    return InjectionReport(score=round(min(score, 1.0), 3), hits=hits)
