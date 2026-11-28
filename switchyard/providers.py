"""Provider adapters: simulated (mock), OpenAI-compatible, and Anthropic."""
from __future__ import annotations

import ast
import asyncio
import hashlib
import operator
import random
import re
import time
from dataclasses import dataclass

import httpx

from .config import ModelSpec


class ProviderError(Exception):
    def __init__(self, message: str, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


@dataclass
class ProviderResult:
    text: str
    tokens_in: int
    tokens_out: int
    latency_ms: float


def est_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _flatten(messages: list[dict]) -> str:
    return "\n".join(f"{m['role']}: {m['content']}" for m in messages)


# ─────────────────────────── Chaos controls (demo) ───────────────────────────
# model_id -> {"failure_rate": float, "extra_latency_ms": int}
CHAOS: dict[str, dict[str, float]] = {}


# ───────────────────────────── Mock provider ─────────────────────────────────
_WORDS = re.compile(r"[A-Za-z][A-Za-z\-]{3,}")
_STOP = {"what", "which", "that", "this", "with", "from", "have", "about", "into", "your", "would",
         "could", "should", "write", "explain", "please", "give", "tell", "make", "there", "their",
         "them", "then", "than", "when", "where", "does", "will", "some", "very", "just", "like",
         "summarize", "summary", "following", "text", "short", "function", "python", "code"}
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.Pow: operator.pow, ast.Mod: operator.mod,
        ast.USub: operator.neg}


def _safe_eval(expr: str) -> float | None:
    def ev(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            if isinstance(node.op, ast.Pow) and abs(ev(node.right)) > 64:
                raise ValueError
            return _OPS[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](ev(node.operand))
        raise ValueError
    try:
        return ev(ast.parse(expr.replace("^", "**"), mode="eval").body)
    except Exception:
        return None


def _keywords(text: str, n: int = 5) -> list[str]:
    seen, out = set(), []
    for w in _WORDS.findall(text):
        lw = w.lower()
        if lw in _STOP or lw in seen:
            continue
        seen.add(lw)
        out.append(lw)
    return out[:n] or ["your", "question"]


def _strong(intent: str, prompt: str, kws: list[str], placeholders: list[str]) -> str:
    k = kws + ["it"] * 5
    ref = f"\n\n(I've kept the details you shared — {', '.join(placeholders)} — exactly as given.)" if placeholders else ""
    if intent == "math":
        m = re.findall(r"[\d\.\s\+\-\*/\^\(\)%]{3,}", prompt)
        val = None
        for cand in sorted(m, key=len, reverse=True):
            if re.search(r"\d\s*[\+\-\*/\^%]\s*\d", cand):
                val = _safe_eval(cand.strip())
                if val is not None:
                    expr = cand.strip()
                    break
        if val is not None:
            val = int(val) if float(val).is_integer() else round(val, 6)
            return (f"Working it through step by step:\n\n1. Parse the expression `{expr}`.\n"
                    f"2. Apply operator precedence (powers, then × ÷, then + −).\n\n**Answer:** {expr} = {val}{ref}")
        return (f"Setting up the problem around {k[0]} and {k[1]}:\n\n1. Define the knowns.\n"
                f"2. Form the equation.\n3. Solve.\n\n**Result:** = 42 (illustrative){ref}")
    if intent == "code":
        name = "_".join(k[:3]).replace("-", "_")
        return (f"Here is a clean implementation for {' '.join(k[:3])}:\n\n```python\n"
                f"def {name}(data):\n    \"\"\"Handle {' '.join(k[:3])}.\"\"\"\n"
                f"    if not data:\n        return []\n    result = []\n    for item in data:\n"
                f"        result.append(item)\n    return result\n```\n\n"
                f"It runs in O(n) time, handles empty input, and keeps {k[0]} logic isolated so it is easy to test.{ref}")
    if intent == "summarize":
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", prompt) if len(s.split()) > 4]
        bullets = "\n".join(f"- {s[:140]}" for s in sentences[:3]) or f"- Core idea: {k[0]} and {k[1]}."
        return f"**Summary** — key points about {k[0]}, {k[1]} and {k[2]}:\n\n{bullets}\n\nOverall: the text centres on {k[0]}.{ref}"
    if intent == "creative":
        return (f"*{k[0].title()} at Dusk*\n\nWhere {k[0]} meets the quiet hour,\n{k[1].title()} hums with hidden power;\n"
                f"Through {k[2]} the lanterns climb,\nAnd {k[0]} keeps its gentle time.\n\n"
                f"A little piece built around {k[0]}, {k[1]} and {k[2]}.{ref}")
    if intent == "reasoning":
        return (f"Let's break down {k[0]} and {k[1]}:\n\n1. **{k[0].title()}** — the main driver; it sets the constraints everything else depends on.\n"
                f"2. **{k[1].title()}** — the trade-off: it adds flexibility at the cost of complexity.\n"
                f"3. **{k[2].title()}** — the deciding factor in practice, because it determines long-term cost and risk.\n\n"
                f"**Bottom line:** weigh {k[0]} against {k[1]}; when {k[2]} matters most, favour the simpler option and measure.{ref}")
    return f"Sure! On {k[0]} and {k[1]}: the short answer is that {k[0]} works best when you keep {k[1]} simple and consistent. Happy to go deeper on {k[2]} if useful.{ref}"


def _weak(intent: str, kws: list[str], placeholders: list[str]) -> str:
    k = kws + ["it"] * 3
    ref = f" ({', '.join(placeholders)})" if placeholders else ""
    if intent == "math":
        return f"I think the answer might be around 40, but I'm not sure{ref}."
    if intent == "code":
        return f"I'm not sure exactly, but maybe you could loop over the {k[0]} and handle it somehow{ref}."
    return f"I think {k[0]} might be related to {k[1]}, but I'm not sure{ref}. Maybe check another source."


async def mock_complete(spec: ModelSpec, messages: list[dict], intent: str) -> ProviderResult:
    t0 = time.perf_counter()
    chaos = CHAOS.get(spec.id, {})
    prompt = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
    seed = int(hashlib.sha1(f"{spec.id}|{prompt}".encode()).hexdigest()[:12], 16)
    rng = random.Random(seed)
    base = float(spec.mock.get("latency_ms", 400))
    await asyncio.sleep((base * rng.uniform(0.7, 1.3) + chaos.get("extra_latency_ms", 0)) / 1000)

    if random.random() < chaos.get("failure_rate", 0.0):
        raise ProviderError(f"{spec.id}: simulated 503 upstream overloaded")

    skill = float(spec.mock.get("skills", {}).get(intent, 0.7))
    difficulty = min(0.15, len(prompt) / 4000)
    kws = _keywords(prompt)
    placeholders = sorted(set(re.findall(r"⟦[A-Z_]+_\d+⟧", prompt)))
    good = rng.random() < (skill - difficulty)
    text = _strong(intent, prompt, kws, placeholders) if good else _weak(intent, kws, placeholders)
    text += f"\n— simulated by {spec.id} (mock provider)"
    return ProviderResult(text, est_tokens(_flatten(messages)), est_tokens(text), (time.perf_counter() - t0) * 1000)


# ───────────────────────── OpenAI-compatible provider ────────────────────────
async def openai_compat_complete(spec: ModelSpec, messages: list[dict], max_tokens: int | None,
                                 temperature: float | None, timeout: float) -> ProviderResult:
    t0 = time.perf_counter()
    headers = {"Content-Type": "application/json"}
    if spec.api_key:
        headers["Authorization"] = f"Bearer {spec.api_key}"
    body: dict = {"model": spec.upstream_model or spec.id, "messages": messages}
    if max_tokens:
        body["max_tokens"] = max_tokens
    if temperature is not None:
        body["temperature"] = temperature
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.post(f"{spec.base_url.rstrip('/')}/chat/completions", json=body, headers=headers)
    except httpx.HTTPError as e:
        raise ProviderError(f"{spec.id}: network error {e.__class__.__name__}") from e
    if r.status_code >= 400:
        raise ProviderError(f"{spec.id}: HTTP {r.status_code} {r.text[:200]}",
                            retryable=r.status_code in (408, 409, 429) or r.status_code >= 500)
    data = r.json()
    text = data["choices"][0]["message"].get("content") or ""
    usage = data.get("usage") or {}
    return ProviderResult(text, usage.get("prompt_tokens") or est_tokens(_flatten(messages)),
                          usage.get("completion_tokens") or est_tokens(text), (time.perf_counter() - t0) * 1000)


# ──────────────────────────── Anthropic provider ─────────────────────────────
async def anthropic_complete(spec: ModelSpec, messages: list[dict], max_tokens: int | None,
                             timeout: float) -> ProviderResult:
    try:
        import anthropic
    except ImportError as e:
        raise ProviderError("anthropic SDK not installed (pip install anthropic)", retryable=False) from e
    t0 = time.perf_counter()
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    convo = [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] in ("user", "assistant")]
    kwargs: dict = {"model": spec.upstream_model or spec.id, "max_tokens": max_tokens or 16000, "messages": convo}
    if system:
        kwargs["system"] = system
    client = anthropic.AsyncAnthropic(api_key=spec.api_key, timeout=timeout, max_retries=0)
    try:
        if spec.server_fallbacks:
            resp = await client.beta.messages.create(**kwargs, betas=["server-side-fallback-2026-07-01"],
                                                     fallbacks="default")
        else:
            resp = await client.messages.create(**kwargs)
    except anthropic.RateLimitError as e:
        raise ProviderError(f"{spec.id}: rate limited") from e
    except anthropic.APIStatusError as e:
        raise ProviderError(f"{spec.id}: HTTP {e.status_code}", retryable=e.status_code >= 500) from e
    except anthropic.APIConnectionError as e:
        raise ProviderError(f"{spec.id}: connection error") from e
    if resp.stop_reason == "refusal":
        raise ProviderError(f"{spec.id}: model declined the request", retryable=True)
    text = "".join(b.text for b in resp.content if b.type == "text")
    return ProviderResult(text, resp.usage.input_tokens, resp.usage.output_tokens, (time.perf_counter() - t0) * 1000)


async def complete(spec: ModelSpec, messages: list[dict], intent: str, max_tokens: int | None,
                   temperature: float | None, timeout: float) -> ProviderResult:
    if spec.provider == "mock":
        return await mock_complete(spec, messages, intent)
    if spec.provider == "openai_compat":
        return await openai_compat_complete(spec, messages, max_tokens, temperature, timeout)
    if spec.provider == "anthropic":
        return await anthropic_complete(spec, messages, max_tokens, timeout)
    raise ProviderError(f"unknown provider {spec.provider}", retryable=False)
