"""The request pipeline.

    Gate ─▶ Firewall ─▶ Cache ─▶ Router ─▶ Model ⇄ Judge ─▶ Release
    (auth,    (PII vault,  (semantic) (intent +   (cascade: escalate
     rate,     injection)             bandit)     while the judge fails)
     budget)
"""
from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .cache import SemanticCache
from .config import KeySpec, ModelSpec, Settings
from .events import EventBus
from .firewall import Vault, injection_score
from .judge import judge
from .providers import ProviderError, complete, est_tokens
from .resilience import Circuit, TokenBucket
from .router import AdaptiveRouter, classify
from .store import TraceStore

STRATEGIES = {"adaptive", "cascade", "fixed"}


class GatewayError(Exception):
    def __init__(self, status: int, code: str, message: str, trace_id: str | None = None, headers: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.trace_id = status, code, message, trace_id
        self.headers = headers or {}


@dataclass
class ChatInput:
    messages: list[dict[str, str]]
    model: str = "auto"
    max_tokens: int | None = None
    temperature: float | None = None
    strategy: str | None = None          # override via header
    no_cache: bool = False


@dataclass
class ChatOutput:
    text: str
    model: str
    tokens_in: int
    tokens_out: int
    trace: dict[str, Any] = field(default_factory=dict)


class Gateway:
    def __init__(self, settings: Settings, store: TraceStore | None = None):
        self.s = settings
        self.events = EventBus()
        self.store = store or TraceStore(settings.section("storage").get("path", "data/switchyard.db"))
        cache_cfg = settings.section("cache")
        self.cache = SemanticCache(cache_cfg.get("similarity", 0.9), cache_cfg.get("max_entries", 1000),
                                   cache_cfg.get("ttl_seconds", 3600))
        self.cache_enabled = bool(cache_cfg.get("enabled", True))
        res = settings.section("resilience")
        self.timeout = float(res.get("timeout_seconds", 60))
        self.circuits = {m.id: Circuit(int(res.get("failure_threshold", 3)), float(res.get("cooldown_seconds", 15)))
                         for m in settings.models}
        self.buckets = {k.key: TokenBucket(k.rpm) for k in settings.keys}
        self.keys = {k.key: k for k in settings.keys}
        self.spend = {k: v for k, v in self.store.spend_by_key().items() if k}

        ladder = settings.ladder
        prices = [m.price_out + m.price_in for m in ladder]
        lo, hi = min(prices), max(prices)
        cost_norm = {m.id: ((m.price_in + m.price_out) - lo) / (hi - lo) if hi > lo else 0.0 for m in ladder}
        rcfg = settings.section("router")
        self.router = AdaptiveRouter([m.id for m in ladder], cost_norm, float(rcfg.get("cost_weight", 0.35)))
        if saved := self.store.load_router():
            self.router.load(saved)
        self.default_strategy = rcfg.get("default_strategy", "adaptive")
        self.threshold = float(rcfg.get("judge_threshold", 0.62))
        self.max_escalations = int(rcfg.get("max_escalations", 2))
        fw = settings.section("firewall")
        self.pii_on = bool(fw.get("pii_redaction", True))
        self.block_score = float(fw.get("injection_block_score", 0.8))
        self.flag_score = float(fw.get("injection_flag_score", 0.4))
        self.auth_required = bool(settings.section("auth").get("required", True))
        self.degrade_at = float(settings.section("budget").get("degrade_at", 0.8))
        self.premium = max(ladder, key=lambda m: m.price_out)
        self._since_persist = 0

    # ───────────────────────────── helpers ─────────────────────────────
    def _stage(self, trace: dict, name: str, t0: float, **info: Any) -> None:
        entry = {"stage": name, "at_ms": round((time.perf_counter() - t0) * 1000, 1), **info}
        trace["stages"].append(entry)
        self.events.emit("stage", trace_id=trace["id"], **entry)

    def _finish(self, trace: dict, t0: float, status: str) -> None:
        trace["status"] = status
        trace["latency_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        self.store.save(trace)
        self.events.emit("done", trace_id=trace["id"], status=status, model=trace.get("final_model"),
                         cost=trace.get("cost", 0), premium_cost=trace.get("premium_cost", 0),
                         cache_hit=trace.get("cache_hit", False), escalations=trace.get("escalations", 0),
                         intent=trace.get("intent"), latency_ms=trace["latency_ms"],
                         pii=trace.get("pii_count", 0), key=trace.get("key_name"))

    def key_view(self) -> list[dict]:
        out = []
        for k in self.s.keys:
            spent = self.spend.get(k.key, 0.0)
            ratio = spent / k.budget_usd if k.budget_usd else 0
            out.append({"name": k.name, "key": k.key[:8] + "…", "budget": k.budget_usd, "spent": round(spent, 6),
                        "used_pct": round(ratio * 100, 1), "rpm": k.rpm,
                        "state": "exhausted" if ratio >= 1 else "degraded" if ratio >= self.degrade_at else "ok"})
        return out

    def _ladder_for(self, max_tier: int) -> list[ModelSpec]:
        return [m for m in self.s.ladder if m.tier <= max_tier]

    # ───────────────────────────── pipeline ────────────────────────────
    async def handle(self, req: ChatInput, api_key: str | None) -> ChatOutput:
        t0 = time.perf_counter()
        trace: dict[str, Any] = {"id": "tr_" + uuid.uuid4().hex[:12], "ts": time.time(), "stages": [],
                                 "attempts": [], "cost": 0.0, "premium_cost": 0.0, "escalations": 0,
                                 "requested_model": req.model}
        # 1 ── Gate: auth, rate limit, budget ───────────────────────────
        key: KeySpec | None = self.keys.get(api_key or "")
        if key is None and self.auth_required:
            raise GatewayError(401, "invalid_api_key", "Missing or unknown virtual API key.")
        self.events.emit("start", trace_id=trace["id"])
        key = key or KeySpec("anonymous", "anonymous", 1e9, 10_000)
        trace["key_name"], trace["api_key"] = key.name, key.key
        bucket = self.buckets.setdefault(key.key, TokenBucket(key.rpm))
        if not bucket.take():
            self._stage(trace, "gate", t0, ok=False, reason="rate limit")
            self._finish(trace, t0, "rate_limited")
            raise GatewayError(429, "rate_limited", f"Rate limit of {key.rpm} rpm exceeded.", trace["id"],
                               {"Retry-After": str(bucket.retry_after)})
        spent = self.spend.get(key.key, 0.0)
        ratio = spent / key.budget_usd if key.budget_usd else 0
        if ratio >= 1:
            self._stage(trace, "gate", t0, ok=False, reason="budget exhausted")
            self._finish(trace, t0, "budget_exceeded")
            raise GatewayError(402, "budget_exceeded", f"Key '{key.name}' spent its ${key.budget_usd} budget.", trace["id"])
        max_tier = key.max_tier
        trace["degraded"] = ratio >= self.degrade_at
        if trace["degraded"]:
            max_tier = min(max_tier, min(m.tier for m in self.s.models))
        self._stage(trace, "gate", t0, ok=True, key=key.name, budget_used_pct=round(ratio * 100, 1),
                    degraded=trace["degraded"])

        # 2 ── Firewall: injection shield + reversible PII vault ─────────
        user_text = "\n".join(m["content"] for m in req.messages if m["role"] == "user")
        inj = injection_score(user_text)
        trace["injection_score"], trace["injection_hits"] = inj.score, inj.hits
        vault = Vault()
        safe_msgs = [{"role": m["role"], "content": vault.redact(m["content"]) if self.pii_on else m["content"]}
                     for m in req.messages]
        trace["pii_count"], trace["pii_kinds"] = vault.count, vault.kinds
        last_user = next((m["content"] for m in reversed(safe_msgs) if m["role"] == "user"), "")
        trace["prompt_preview"] = last_user[:160]
        trace["provider_saw"] = safe_msgs
        if inj.score >= self.block_score:
            self._stage(trace, "firewall", t0, ok=False, injection=inj.score, hits=inj.hits, pii=vault.count)
            self._finish(trace, t0, "blocked")
            raise GatewayError(400, "prompt_injection_blocked",
                               f"Request blocked by prompt firewall (score {inj.score}: {', '.join(inj.hits)}).", trace["id"])
        self._stage(trace, "firewall", t0, ok=True, injection=inj.score, flagged=inj.score >= self.flag_score,
                    hits=inj.hits, pii=vault.count, pii_kinds=vault.kinds)

        # 3 ── Intent + strategy ─────────────────────────────────────────
        intent, conf = classify(last_user)
        trace["intent"], trace["intent_confidence"] = intent, conf
        fixed_model = self.s.model(req.model)
        if req.model not in ("auto", "", None) and fixed_model is None and not req.model.startswith("switchyard/"):
            self._finish(trace, t0, "error")
            raise GatewayError(404, "model_not_found", f"Model '{req.model}' is not configured or not enabled.")
        strategy = (req.strategy or (req.model.split("/", 1)[1] if req.model and req.model.startswith("switchyard/") else None)
                    or ("fixed" if fixed_model else self.default_strategy))
        if strategy not in STRATEGIES:
            strategy = self.default_strategy
        trace["strategy"] = strategy

        # 4 ── Semantic cache ────────────────────────────────────────────
        system_hash = hashlib.sha1("".join(m["content"] for m in safe_msgs if m["role"] == "system").encode()).hexdigest()[:8]
        convo = "\n".join(f"{m['role']}:{m['content']}" for m in safe_msgs if m["role"] != "system")
        scope = f"{fixed_model.id if fixed_model else 'auto'}|{system_hash}"
        use_cache = self.cache_enabled and not req.no_cache and (req.temperature is None or req.temperature <= 0.7)
        if use_cache:
            hit, sim = self.cache.lookup(convo, scope)
            if hit:
                text = vault.rehydrate(hit.response)
                tin, tout = est_tokens(convo), est_tokens(hit.response)
                trace.update(cache_hit=True, final_model=hit.model, response_redacted=hit.response,
                             premium_cost=self.premium.cost(tin, tout), tokens_in=tin, tokens_out=tout)
                self._stage(trace, "cache", t0, hit=True, similarity=round(sim, 3), model=hit.model)
                self._finish(trace, t0, "ok")
                return ChatOutput(text, hit.model, tin, tout, trace)
            self._stage(trace, "cache", t0, hit=False, best_similarity=round(sim, 3))
        else:
            self._stage(trace, "cache", t0, hit=False, skipped=True)

        # 5 ── Route ─────────────────────────────────────────────────────
        ladder = self._ladder_for(max_tier)
        if fixed_model:
            others = sorted((m for m in ladder if m.id != fixed_model.id), key=lambda m: abs(m.tier - fixed_model.tier))
            plan = [fixed_model] + others
            samples: dict[str, float] = {}
        else:
            if strategy == "adaptive":
                start_id, samples = self.router.choose_start(intent, [m.id for m in ladder if self.circuits[m.id].allow()] or [ladder[0].id])
            else:
                start_id, samples = ladder[0].id, {}
            idx = next(i for i, m in enumerate(ladder) if m.id == start_id)
            plan = ladder[idx:] + list(reversed(ladder[:idx]))   # upward first, then downward as last-resort failover
        self._stage(trace, "route", t0, strategy=strategy, intent=intent, confidence=conf,
                    plan=[m.id for m in plan], samples=samples, max_tier=max_tier)

        # 6 ── Execute with verify-then-release cascade ──────────────────
        answers: list[tuple[float, ModelSpec, Any]] = []
        start_tier = plan[0].tier
        for spec in plan:
            circuit = self.circuits[spec.id]
            if not circuit.allow():
                trace["attempts"].append({"model": spec.id, "ok": False, "skipped": True, "error": "circuit open"})
                self._stage(trace, "model", t0, model=spec.id, ok=False, skipped=True, error="circuit open")
                continue
            # a cascade only climbs; lower rungs are reached only as failover once nothing answered
            if answers and spec.tier < start_tier:
                break
            self.events.emit("call", trace_id=trace["id"], model=spec.id)
            try:
                res = await asyncio.wait_for(
                    complete(spec, safe_msgs, intent, req.max_tokens, req.temperature, self.timeout), self.timeout)
            except (ProviderError, asyncio.TimeoutError) as e:
                circuit.record_failure()
                msg = str(e) or "timeout"
                trace["attempts"].append({"model": spec.id, "ok": False, "error": msg})
                self._stage(trace, "model", t0, model=spec.id, ok=False, error=msg, circuit=circuit.state)
                self.events.emit("circuit", model=spec.id, **circuit.view())
                continue
            circuit.record_success(res.latency_ms)
            cost = spec.cost(res.tokens_in, res.tokens_out)
            trace["cost"] += cost
            verdict = judge(last_user, res.text, intent, self.threshold)
            answers.append((verdict.score, spec, res))
            trace["attempts"].append({"model": spec.id, "ok": True, "latency_ms": round(res.latency_ms),
                                      "tokens_in": res.tokens_in, "tokens_out": res.tokens_out,
                                      "cost": round(cost, 8), "judge": verdict.score, "passed": verdict.passed,
                                      "reasons": verdict.reasons, "answer_redacted": res.text})
            self._stage(trace, "model", t0, model=spec.id, ok=True, latency_ms=round(res.latency_ms), cost=cost)
            self._stage(trace, "judge", t0, model=spec.id, score=verdict.score, passed=verdict.passed, reasons=verdict.reasons)
            if strategy != "fixed":
                self.router.update(intent, spec.id, verdict.passed)
            done = (verdict.passed or strategy == "fixed" or trace["escalations"] >= self.max_escalations)
            remaining_up = [m for m in plan[plan.index(spec) + 1:] if m.tier >= spec.tier]
            if done or not remaining_up:
                break
            trace["escalations"] += 1
            self._stage(trace, "escalate", t0, from_model=spec.id, to_model=remaining_up[0].id,
                        reason=f"judge {verdict.score} < {self.threshold}")

        if not answers:
            trace["final_model"] = None
            self._finish(trace, t0, "error")
            raise GatewayError(503, "all_providers_failed", "Every model in the plan failed or is circuit-open.", trace["id"])

        # prefer the answer that passed (the last one that did); otherwise highest score
        passed = [a for a in answers if a[0] >= self.threshold]
        best_score, best_spec, best = passed[-1] if passed else max(answers, key=lambda a: a[0])

        text = vault.rehydrate(best.text)
        trace.update(final_model=best_spec.id, judge_score=best_score, response_redacted=best.text,
                     tokens_in=best.tokens_in, tokens_out=best.tokens_out,
                     premium_cost=self.premium.cost(best.tokens_in, best.tokens_out))
        self.spend[key.key] = self.spend.get(key.key, 0.0) + trace["cost"]
        if use_cache and best_score >= self.threshold:
            self.cache.store(convo, scope, best.text, best_spec.id)
        self._stage(trace, "release", t0, model=best_spec.id, score=best_score, pii_restored=vault.count)
        self._finish(trace, t0, "ok")

        self._since_persist += 1
        if self._since_persist >= 5:
            self.store.save_router(self.router.snapshot())
            self._since_persist = 0
        return ChatOutput(text, best_spec.id, best.tokens_in, best.tokens_out, trace)

    # ───────────────────────────── extras ──────────────────────────────
    def feedback(self, trace_id: str, rating: int) -> dict:
        t = self.store.get(trace_id)
        if not t:
            raise GatewayError(404, "trace_not_found", "No such trace.")
        self.store.set_feedback(trace_id, rating)
        if t.get("intent") and t.get("final_model") and not t.get("cache_hit"):
            self.router.update(t["intent"], t["final_model"], rating > 0, weight=2.0)
            self.store.save_router(self.router.snapshot())
        self.events.emit("feedback", trace_id=trace_id, rating=rating)
        return {"ok": True, "trace_id": trace_id, "rating": rating}

    async def replay(self, trace_id: str, model_id: str) -> dict:
        t = self.store.get(trace_id)
        if not t:
            raise GatewayError(404, "trace_not_found", "No such trace.")
        spec = self.s.model(model_id)
        if not spec:
            raise GatewayError(404, "model_not_found", f"Model '{model_id}' is not enabled.")
        msgs = t["provider_saw"]
        intent = t.get("intent") or "chat"
        last_user = next((m["content"] for m in reversed(msgs) if m["role"] == "user"), "")
        try:
            res = await complete(spec, msgs, intent, None, None, self.timeout)
        except ProviderError as e:
            return {"ok": False, "model": model_id, "error": str(e)}
        v = judge(last_user, res.text, intent, self.threshold)
        return {"ok": True, "model": model_id, "answer_redacted": res.text, "judge": v.score, "passed": v.passed,
                "reasons": v.reasons, "latency_ms": round(res.latency_ms),
                "cost": spec.cost(res.tokens_in, res.tokens_out),
                "original": {"model": t.get("final_model"), "judge": t.get("judge_score"), "cost": t.get("cost"),
                             "answer_redacted": t.get("response_redacted")}}

    def reset(self) -> None:
        self.store.reset()
        self.cache.clear()
        self.router.reset()
        self.spend.clear()
        for c in self.circuits.values():
            c.__init__(c.threshold, c.cooldown)
        self.events.emit("reset")
