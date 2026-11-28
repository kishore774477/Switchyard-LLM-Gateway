"""Per-model circuit breakers and per-key token-bucket rate limiting."""
from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass
class Circuit:
    threshold: int
    cooldown: float
    state: str = "closed"           # closed | open | half_open
    failures: int = 0
    opened_at: float = 0.0
    calls: int = 0
    errors: int = 0
    latency_ms: list[float] = field(default_factory=list)

    def allow(self) -> bool:
        if self.state == "open":
            if time.time() - self.opened_at >= self.cooldown:
                self.state = "half_open"
                return True
            return False
        return True

    def record_success(self, latency_ms: float) -> None:
        self.calls += 1
        self.failures = 0
        self.state = "closed"
        self.latency_ms.append(latency_ms)
        del self.latency_ms[:-200]

    def record_failure(self) -> None:
        self.calls += 1
        self.errors += 1
        self.failures += 1
        if self.state == "half_open" or self.failures >= self.threshold:
            self.state = "open"
            self.opened_at = time.time()

    def view(self) -> dict:
        lat = sorted(self.latency_ms)
        retry_in = max(0.0, self.cooldown - (time.time() - self.opened_at)) if self.state == "open" else 0.0
        return {"state": self.state, "calls": self.calls, "errors": self.errors,
                "consecutive_failures": self.failures, "retry_in_s": round(retry_in, 1),
                "p50_ms": round(lat[len(lat) // 2]) if lat else None,
                "p95_ms": round(lat[int(len(lat) * 0.95) - 1]) if len(lat) >= 2 else (round(lat[0]) if lat else None)}


class TokenBucket:
    def __init__(self, rpm: int):
        self.capacity = float(rpm)
        self.tokens = float(rpm)
        self.rate = rpm / 60.0
        self.updated = time.monotonic()

    def take(self) -> bool:
        now = time.monotonic()
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
        self.updated = now
        if self.tokens >= 1:
            self.tokens -= 1
            return True
        return False

    @property
    def retry_after(self) -> float:
        return round(max(0.0, (1 - self.tokens) / self.rate), 2)
