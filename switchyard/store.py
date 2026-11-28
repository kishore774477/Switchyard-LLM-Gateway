"""Flight recorder: every request's full trace is persisted in SQLite."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS traces (
    id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    key_name TEXT, api_key TEXT,
    intent TEXT, strategy TEXT, final_model TEXT, status TEXT,
    cost REAL DEFAULT 0, premium_cost REAL DEFAULT 0, latency_ms REAL DEFAULT 0,
    cache_hit INTEGER DEFAULT 0, escalations INTEGER DEFAULT 0,
    pii_count INTEGER DEFAULT 0, injection_score REAL DEFAULT 0,
    degraded INTEGER DEFAULT 0, feedback INTEGER DEFAULT 0,
    data TEXT
);
CREATE INDEX IF NOT EXISTS idx_traces_ts ON traces(ts);
CREATE TABLE IF NOT EXISTS router_state (id INTEGER PRIMARY KEY CHECK (id = 1), state TEXT);
"""

COLUMNS = ["id", "ts", "key_name", "api_key", "intent", "strategy", "final_model", "status", "cost",
           "premium_cost", "latency_ms", "cache_hit", "escalations", "pii_count", "injection_score",
           "degraded", "feedback"]


class TraceStore:
    def __init__(self, path: str | Path):
        path = Path(path)
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript(SCHEMA)

    def save(self, trace: dict[str, Any]) -> None:
        row = [trace.get(c) for c in COLUMNS]
        row[COLUMNS.index("cache_hit")] = int(bool(trace.get("cache_hit")))
        row[COLUMNS.index("degraded")] = int(bool(trace.get("degraded")))
        with self.lock:
            self.db.execute(
                f"INSERT OR REPLACE INTO traces ({','.join(COLUMNS)}, data) VALUES ({','.join('?' * len(COLUMNS))}, ?)",
                row + [json.dumps(trace, default=str)])
            self.db.commit()

    def get(self, trace_id: str) -> dict[str, Any] | None:
        with self.lock:
            r = self.db.execute("SELECT data, feedback FROM traces WHERE id = ?", (trace_id,)).fetchone()
        if not r:
            return None
        d = json.loads(r["data"])
        d["feedback"] = r["feedback"]
        return d

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.db.execute(
                f"SELECT {','.join(COLUMNS)}, json_extract(data, '$.prompt_preview') AS preview, "
                "json_extract(data, '$.attempts') AS attempts FROM traces ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            attempts = json.loads(d.pop("attempts") or "[]")
            d["path"] = [{"model": a["model"], "ok": a.get("ok"), "passed": a.get("passed"),
                          "skipped": a.get("skipped", False)} for a in attempts]
            d.pop("api_key", None)
            out.append(d)
        return out

    def set_feedback(self, trace_id: str, rating: int) -> None:
        with self.lock:
            self.db.execute("UPDATE traces SET feedback = ? WHERE id = ?", (rating, trace_id))
            self.db.commit()

    def spend_by_key(self) -> dict[str, float]:
        with self.lock:
            rows = self.db.execute("SELECT api_key, SUM(cost) s FROM traces GROUP BY api_key").fetchall()
        return {r["api_key"]: r["s"] or 0.0 for r in rows}

    def stats(self) -> dict[str, Any]:
        with self.lock:
            q = self.db.execute
            tot = dict(q("""SELECT COUNT(*) n, COALESCE(SUM(cost),0) cost, COALESCE(SUM(premium_cost),0) premium,
                    COALESCE(AVG(CASE WHEN status='ok' THEN latency_ms END),0) avg_latency,
                    COALESCE(SUM(cache_hit),0) cache_hits, COALESCE(SUM(escalations),0) escalations,
                    COALESCE(SUM(CASE WHEN escalations>0 THEN 1 ELSE 0 END),0) escalated_requests,
                    COALESCE(SUM(CASE WHEN status='blocked' THEN 1 ELSE 0 END),0) blocked,
                    COALESCE(SUM(CASE WHEN status='error' THEN 1 ELSE 0 END),0) errors,
                    COALESCE(SUM(CASE WHEN status IN ('rate_limited','budget_exceeded') THEN 1 ELSE 0 END),0) throttled,
                    COALESCE(SUM(pii_count),0) pii, COALESCE(SUM(degraded),0) degraded
                    FROM traces""").fetchone())
            lat = [r[0] for r in q("SELECT latency_ms FROM traces WHERE status='ok' ORDER BY latency_ms").fetchall()]
            by_model = [dict(r) for r in q("""SELECT final_model model, COUNT(*) n, SUM(cost) cost
                    FROM traces WHERE status='ok' AND cache_hit=0 GROUP BY final_model ORDER BY n DESC""").fetchall()]
            by_intent = [dict(r) for r in q("""SELECT intent, COUNT(*) n, AVG(escalations) avg_esc
                    FROM traces WHERE intent IS NOT NULL GROUP BY intent ORDER BY n DESC""").fetchall()]
            series = [dict(r) for r in q("""SELECT ts, cost, premium_cost FROM traces
                    WHERE status='ok' ORDER BY ts DESC LIMIT 400""").fetchall()][::-1]
        tot["p95_latency"] = lat[int(len(lat) * 0.95) - 1] if len(lat) >= 2 else (lat[0] if lat else 0)
        tot["saved"] = max(0.0, tot["premium"] - tot["cost"])
        tot["saved_pct"] = (tot["saved"] / tot["premium"] * 100) if tot["premium"] else 0.0
        return {"totals": tot, "by_model": by_model, "by_intent": by_intent, "series": series}

    def save_router(self, state: dict) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO router_state (id, state) VALUES (1, ?)", (json.dumps(state),))
            self.db.commit()

    def load_router(self) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT state FROM router_state WHERE id = 1").fetchone()
        return json.loads(r["state"]) if r else None

    def reset(self) -> None:
        with self.lock:
            self.db.execute("DELETE FROM traces")
            self.db.execute("DELETE FROM router_state")
            self.db.commit()
