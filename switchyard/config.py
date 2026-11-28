"""Configuration loading: config.yaml + optional .env file."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path) -> None:
    """Tiny .env reader (KEY=VALUE lines). Existing env vars win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


@dataclass
class ModelSpec:
    id: str
    provider: str
    tier: int
    price_in: float          # USD per 1M input tokens
    price_out: float         # USD per 1M output tokens
    base_url: str | None = None
    api_key_env: str | None = None
    upstream_model: str | None = None
    server_fallbacks: bool = False
    mock: dict[str, Any] = field(default_factory=dict)

    @property
    def api_key(self) -> str | None:
        return os.environ.get(self.api_key_env) if self.api_key_env else None

    def cost(self, tokens_in: int, tokens_out: int) -> float:
        return (tokens_in * self.price_in + tokens_out * self.price_out) / 1_000_000


@dataclass
class KeySpec:
    key: str
    name: str
    budget_usd: float
    rpm: int
    max_tier: int = 99


@dataclass
class Settings:
    raw: dict[str, Any]
    models: list[ModelSpec]
    keys: list[KeySpec]

    def section(self, name: str) -> dict[str, Any]:
        return self.raw.get(name, {}) or {}

    @property
    def ladder(self) -> list[ModelSpec]:
        """Enabled models ordered cheapest → strongest."""
        return sorted(self.models, key=lambda m: (m.tier, m.price_out))

    def model(self, model_id: str) -> ModelSpec | None:
        return next((m for m in self.models if m.id == model_id), None)


def _is_enabled(entry: dict[str, Any]) -> bool:
    flag = entry.get("enabled", True)
    if flag == "auto":
        env = entry.get("api_key_env")
        return bool(env and os.environ.get(env))
    return bool(flag)


def load_settings(path: str | Path | None = None) -> Settings:
    load_dotenv(ROOT / ".env")
    cfg_path = Path(path or os.environ.get("SWITCHYARD_CONFIG", ROOT / "config.yaml"))
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}

    models = []
    for m in raw.get("models", []):
        if not _is_enabled(m):
            continue
        models.append(ModelSpec(
            id=m["id"], provider=m["provider"], tier=int(m.get("tier", 1)),
            price_in=float(m.get("price_in", 0)), price_out=float(m.get("price_out", 0)),
            base_url=m.get("base_url"), api_key_env=m.get("api_key_env"),
            upstream_model=m.get("upstream_model"),
            server_fallbacks=bool(m.get("server_fallbacks", False)),
            mock=m.get("mock", {}) or {},
        ))
    if not models:
        raise RuntimeError("No models enabled in config.yaml")

    keys = [KeySpec(key=k["key"], name=k.get("name", k["key"]),
                    budget_usd=float(k.get("budget_usd", 1e9)), rpm=int(k.get("rpm", 600)),
                    max_tier=int(k.get("max_tier", 99)))
            for k in raw.get("keys", [])]
    return Settings(raw=raw, models=models, keys=keys)
