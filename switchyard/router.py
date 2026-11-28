"""Intent classification + a cost-aware Thompson-sampling bandit.

The bandit does not pick "the best model". It picks the rung of the model
ladder to *start the cascade on*, separately for each intent. If a cheap
model keeps passing the judge for "chat" prompts, chat traffic starts there;
if it keeps failing on "math", math traffic learns to start higher up.
"""
from __future__ import annotations

import random
import re
from dataclasses import dataclass

INTENTS = ["chat", "summarize", "creative", "reasoning", "code", "math"]

_RULES: dict[str, list[tuple[re.Pattern[str], float]]] = {
    "code": [
        (re.compile(r"```|\bdef\s|\bfunction\b|\bclass\s|=>|\bimport\s|#include"), 2.0),
        (re.compile(r"\b(?:python|javascript|typescript|java|c\+\+|rust|golang|sql|regex|html|css|react|api|bug|debug|compile|stack ?trace|exception|refactor|code|script|algorithm)\b", re.I), 1.2),
    ],
    "math": [
        (re.compile(r"\d+\s*[\+\-\*/\^%]\s*\d+"), 1.8),
        (re.compile(r"\b(?:solve|equation|integral|derivative|calculate|compute|probability|percent(?:age)?|sum of|prime|factorial|matrix|sqrt|square root)\b", re.I), 1.3),
    ],
    "summarize": [
        (re.compile(r"\b(?:summari[sz]e|summary|tl;?dr|condense|key points|in short|shorten|brief overview)\b", re.I), 2.2),
    ],
    "creative": [
        (re.compile(r"\b(?:poem|story|haiku|lyrics|slogan|tagline|joke|limerick|fiction|creative|imagine|brainstorm|names? for)\b", re.I), 2.0),
        (re.compile(r"\bwrite (?:a|an|me)\b", re.I), 0.6),
    ],
    "reasoning": [
        (re.compile(r"\b(?:why|explain|compare|difference between|pros and cons|analy[sz]e|evaluate|trade-?offs?|reason|argue|should i|implications?)\b", re.I), 1.2),
    ],
}


def classify(text: str) -> tuple[str, float]:
    scores = {i: 0.0 for i in INTENTS}
    for intent, rules in _RULES.items():
        for pattern, w in rules:
            n = len(pattern.findall(text))
            if n:
                scores[intent] += w * min(n, 3) ** 0.5
    best = max(scores, key=scores.get)
    if scores[best] == 0:
        return "chat", 0.6
    total = sum(scores.values())
    return best, round(scores[best] / total, 2)


@dataclass
class Arm:
    alpha: float = 1.0
    beta: float = 1.0
    pulls: int = 0

    @property
    def mean(self) -> float:
        return self.alpha / (self.alpha + self.beta)


class AdaptiveRouter:
    def __init__(self, ladder_ids: list[str], cost_norm: dict[str, float], cost_weight: float = 0.35,
                 rng: random.Random | None = None):
        self.ladder = ladder_ids
        self.cost_norm = cost_norm          # 0 (cheapest) … 1 (most expensive)
        self.cost_weight = cost_weight
        self.rng = rng or random.Random()
        self.arms: dict[str, dict[str, Arm]] = {i: {m: Arm() for m in ladder_ids} for i in INTENTS}

    def choose_start(self, intent: str, allowed: list[str]) -> tuple[str, dict[str, float]]:
        """Thompson sample each allowed arm, penalise price, return best."""
        samples = {}
        for m in allowed:
            arm = self.arms[intent][m]
            theta = self.rng.betavariate(arm.alpha, arm.beta)
            samples[m] = round(theta - self.cost_weight * self.cost_norm.get(m, 0.0), 4)
        return max(samples, key=samples.get), samples

    def update(self, intent: str, model: str, success: bool, weight: float = 1.0) -> None:
        arm = self.arms.setdefault(intent, {}).setdefault(model, Arm())
        arm.pulls += 1
        if success:
            arm.alpha += weight
        else:
            arm.beta += weight

    def snapshot(self) -> dict[str, dict[str, dict[str, float]]]:
        return {i: {m: {"alpha": a.alpha, "beta": a.beta, "mean": round(a.mean, 3), "pulls": a.pulls}
                    for m, a in arms.items()} for i, arms in self.arms.items()}

    def load(self, state: dict[str, dict[str, dict[str, float]]]) -> None:
        for intent, arms in state.items():
            for m, s in arms.items():
                if intent in self.arms and m in self.arms[intent]:
                    self.arms[intent][m] = Arm(s["alpha"], s["beta"], int(s.get("pulls", 0)))

    def reset(self) -> None:
        self.arms = {i: {m: Arm() for m in self.ladder} for i in INTENTS}
