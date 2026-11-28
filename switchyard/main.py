"""HTTP layer: OpenAI-compatible API + admin API + live dashboard."""
from __future__ import annotations

import asyncio
import json
import random
import time
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Header, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import ROOT, Settings, load_settings
from .gateway import ChatInput, Gateway, GatewayError
from .providers import CHAOS
from .samples import SAMPLE_PROMPTS

DASHBOARD = ROOT / "dashboard"


# ──────────────────────────────── schemas ────────────────────────────────
class Message(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str | list[dict[str, Any]]

    def text(self) -> str:
        if isinstance(self.content, str):
            return self.content
        return "\n".join(p.get("text", "") for p in self.content if p.get("type") == "text")


class ChatRequest(BaseModel):
    model: str = "auto"
    messages: list[Message] = Field(min_length=1)
    max_tokens: int | None = None
    temperature: float | None = None
    stream: bool = False


class FeedbackRequest(BaseModel):
    trace_id: str
    rating: Literal[1, -1]


class ReplayRequest(BaseModel):
    model: str


class ChaosRequest(BaseModel):
    model: str
    failure_rate: float = Field(0.0, ge=0, le=1)
    extra_latency_ms: int = Field(0, ge=0, le=20000)


class SimulateRequest(BaseModel):
    count: int = Field(30, ge=1, le=500)
    key: str = "sk-sy-demo"
    concurrency: int = Field(3, ge=1, le=10)


def _bearer(authorization: str | None, x_api_key: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return x_api_key


def _error(e: GatewayError) -> JSONResponse:
    return JSONResponse(status_code=e.status, headers=e.headers,
                        content={"error": {"message": e.message, "type": e.code, "trace_id": e.trace_id}})


def create_app(settings: Settings | None = None, gateway: Gateway | None = None) -> FastAPI:
    settings = settings or load_settings()
    gw = gateway or Gateway(settings)
    app = FastAPI(title="Switchyard LLM Gateway", version="1.0.0",
                  description="Adaptive, privacy-first LLM gateway with learned cascade routing.")
    app.state.gateway = gw
    sim_state = {"running": False, "done": 0, "total": 0}

    # ─────────────────────────── public API ────────────────────────────
    @app.get("/health")
    async def health():
        return {"status": "ok", "models": len(settings.models), "time": time.time()}

    @app.get("/v1/models")
    async def models():
        data = [{"id": m.id, "object": "model", "owned_by": m.provider, "tier": m.tier} for m in settings.ladder]
        data += [{"id": f"switchyard/{s}", "object": "model", "owned_by": "switchyard"} for s in ("adaptive", "cascade")]
        return {"object": "list", "data": [{"id": "auto", "object": "model", "owned_by": "switchyard"}] + data}

    @app.post("/v1/chat/completions")
    async def chat(body: ChatRequest, authorization: str | None = Header(None), x_api_key: str | None = Header(None),
                   x_switchyard_strategy: str | None = Header(None), x_switchyard_cache: str | None = Header(None)):
        req = ChatInput(messages=[{"role": m.role, "content": m.text()} for m in body.messages], model=body.model,
                        max_tokens=body.max_tokens, temperature=body.temperature, strategy=x_switchyard_strategy,
                        no_cache=(x_switchyard_cache or "").lower() == "off")
        try:
            out = await gw.handle(req, _bearer(authorization, x_api_key))
        except GatewayError as e:
            return _error(e)
        t = out.trace
        meta = {"trace_id": t["id"], "intent": t.get("intent"), "strategy": t.get("strategy"),
                "path": [a["model"] for a in t["attempts"] if not a.get("skipped")],
                "escalations": t["escalations"], "cache_hit": bool(t.get("cache_hit")),
                "cost_usd": round(t["cost"], 8), "premium_cost_usd": round(t["premium_cost"], 8),
                "saved_usd": round(max(0.0, t["premium_cost"] - t["cost"]), 8),
                "judge_score": t.get("judge_score"), "pii_redacted": t.get("pii_count", 0),
                "injection_score": t.get("injection_score", 0), "degraded": bool(t.get("degraded"))}
        headers = {"x-switchyard-trace": t["id"], "x-switchyard-model": out.model,
                   "x-switchyard-cost": f"{t['cost']:.8f}"}
        cid, created = "chatcmpl-" + t["id"][3:], int(time.time())

        if body.stream:
            async def gen():
                # verify-then-release: the answer is judged before streaming starts
                words = out.text.split(" ")
                for i, w in enumerate(words):
                    chunk = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": out.model,
                             "choices": [{"index": 0, "delta": ({"role": "assistant"} if i == 0 else {}) | {"content": w + (" " if i < len(words) - 1 else "")},
                                          "finish_reason": None}]}
                    yield f"data: {json.dumps(chunk)}\n\n"
                    await asyncio.sleep(0.012)
                end = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": out.model,
                       "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "switchyard": meta}
                yield f"data: {json.dumps(end)}\n\ndata: [DONE]\n\n"
            return StreamingResponse(gen(), media_type="text/event-stream", headers=headers)

        return JSONResponse(headers=headers, content={
            "id": cid, "object": "chat.completion", "created": created, "model": out.model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": out.text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": out.tokens_in, "completion_tokens": out.tokens_out,
                      "total_tokens": out.tokens_in + out.tokens_out},
            "switchyard": meta})

    @app.post("/v1/feedback")
    async def feedback(body: FeedbackRequest):
        try:
            return gw.feedback(body.trace_id, body.rating)
        except GatewayError as e:
            return _error(e)

    # ─────────────────────────── admin API ─────────────────────────────
    @app.get("/admin/stats")
    async def stats():
        s = gw.store.stats()
        s["cache"] = {"entries": len(gw.cache.entries), "hit_rate": round(gw.cache.hit_rate, 3)}
        s["keys"] = gw.key_view()
        s["simulation"] = sim_state
        return s

    @app.get("/admin/traces")
    async def traces(limit: int = 60):
        return gw.store.recent(min(limit, 500))

    @app.get("/admin/traces/{trace_id}")
    async def trace(trace_id: str):
        t = gw.store.get(trace_id)
        if not t:
            return JSONResponse(status_code=404, content={"error": "not found"})
        if t.get("api_key"):
            t["api_key"] = t["api_key"][:8] + "…"
        return t

    @app.post("/admin/traces/{trace_id}/replay")
    async def replay(trace_id: str, body: ReplayRequest):
        try:
            return await gw.replay(trace_id, body.model)
        except GatewayError as e:
            return _error(e)

    @app.get("/admin/router")
    async def router_state():
        return {"ladder": [{"id": m.id, "tier": m.tier, "cost_norm": round(gw.router.cost_norm[m.id], 3)}
                           for m in settings.ladder],
                "cost_weight": gw.router.cost_weight, "threshold": gw.threshold, "arms": gw.router.snapshot()}

    @app.get("/admin/models")
    async def model_state():
        return [{"id": m.id, "provider": m.provider, "tier": m.tier, "price_in": m.price_in, "price_out": m.price_out,
                 "circuit": gw.circuits[m.id].view(), "chaos": CHAOS.get(m.id, {})} for m in settings.ladder]

    @app.post("/admin/chaos")
    async def chaos(body: ChaosRequest):
        if not settings.model(body.model):
            return JSONResponse(status_code=404, content={"error": "unknown model"})
        CHAOS[body.model] = {"failure_rate": body.failure_rate, "extra_latency_ms": body.extra_latency_ms}
        gw.events.emit("chaos", model=body.model, **CHAOS[body.model])
        return {"ok": True, "model": body.model, **CHAOS[body.model]}

    @app.post("/admin/simulate")
    async def simulate(body: SimulateRequest):
        if sim_state["running"]:
            return {"ok": False, "message": "simulation already running", **sim_state}
        sim_state.update(running=True, done=0, total=body.count)
        sem = asyncio.Semaphore(body.concurrency)

        async def one():
            async with sem:
                prompt = random.choice(SAMPLE_PROMPTS)
                try:
                    out = await gw.handle(ChatInput(messages=[{"role": "user", "content": prompt}]), body.key)
                    if random.random() < 0.15:     # some users leave feedback
                        gw.feedback(out.trace["id"], 1 if out.trace.get("judge_score", 1) >= gw.threshold else -1)
                except GatewayError:
                    pass
                sim_state["done"] += 1
                await asyncio.sleep(random.uniform(0.1, 0.5))

        async def run():
            try:
                await asyncio.gather(*(one() for _ in range(body.count)))
            finally:
                sim_state["running"] = False
                gw.store.save_router(gw.router.snapshot())
        asyncio.create_task(run())
        return {"ok": True, "started": body.count}

    @app.post("/admin/reset")
    async def reset():
        gw.reset()
        CHAOS.clear()
        return {"ok": True}

    @app.get("/admin/events")
    async def events(request: Request):
        q = gw.events.subscribe()

        async def stream():
            try:
                yield "event: hello\ndata: {}\n\n"
                while not await request.is_disconnected():
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=15)
                        yield f"data: {json.dumps(ev, default=str)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keep-alive\n\n"
            finally:
                gw.events.unsubscribe(q)
        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ─────────────────────────── dashboard ─────────────────────────────
    if DASHBOARD.exists():
        app.mount("/static", StaticFiles(directory=DASHBOARD), name="static")

        @app.get("/", include_in_schema=False)
        async def index():
            return FileResponse(DASHBOARD / "index.html")

    return app
