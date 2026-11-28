"""Start Switchyard:  python run.py   (then open http://127.0.0.1:8080)"""
import os
import sys

import uvicorn

from switchyard.config import load_settings

if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    cfg = load_settings().section("server")
    host = os.environ.get("SWITCHYARD_HOST", cfg.get("host", "127.0.0.1"))
    port = int(os.environ.get("SWITCHYARD_PORT", cfg.get("port", 8080)))
    print(f"\n  🚉  Switchyard LLM Gateway  →  http://{host}:{port}\n      API docs  →  http://{host}:{port}/docs\n")
    uvicorn.run("switchyard.main:create_app", factory=True, host=host, port=port, log_level="warning")
