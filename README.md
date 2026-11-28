# 🚉 Switchyard — an adaptive, privacy-first LLM gateway

Switchyard sits between your applications and LLM providers. Apps call **one
OpenAI-compatible endpoint**. For every request, Switchyard decides which model
should answer, checks the answer before releasing it, keeps personal data away
from the provider, and records everything for later inspection.

It works out of the box with **three simulated models**, so the whole system
(routing, learning, failover, budgets, dashboard) can be demonstrated with no
API keys. Add real keys (Anthropic, Groq, Gemini, Ollama, anything
OpenAI-compatible) and those models join the routing automatically.

---

## What makes it different

Most gateways (LiteLLM, Portkey, Kong AI) are **static**: you write routing rules
and fallback lists by hand. Switchyard **learns** routing from its own traffic,
and treats privacy and cost as part of the pipeline itself.

| Idea | What it does |
|---|---|
| **Learned cascade routing** | Models form a ladder from cheap to strong. For each *intent* (chat, code, math, summarize, creative, reasoning), a Thompson-sampling bandit learns which rung to **start** on. Cheap models get the work they are good at; hard work starts higher up. |
| **Verify-then-release** | A judge scores every answer (hedging, topic coverage, a code block for code, a result for math…). Below the threshold, the request is **escalated** to the next model instead of returning a weak answer. Each verdict also trains the bandit. |
| **Reversible PII vault** | Emails, phone numbers, card numbers (Luhn-checked), Aadhaar, PAN, IPs and API keys become placeholders such as `⟦EMAIL_1⟧` **before** the prompt leaves the gateway. They are restored in the reply. The provider never sees them, and neither the logs nor the cache ever store them. |
| **Prompt-injection firewall** | Weighted heuristics block or flag attacks such as "ignore previous instructions", system-prompt extraction, persona jailbreaks and role-token smuggling. |
| **Budget slowdown, not a hard stop** | Each virtual key has a budget. At 80% of it, the key is moved to the cheapest models. At 100%, requests are refused with HTTP 402. Apps keep working while spending slows down. |
| **Semantic cache (no dependencies)** | Feature-hashed embeddings (word + bigram + character trigram) match paraphrases such as *"What is the capital of Australia?"* and *"what's the capital of australia"*. |
| **Circuit breakers and failover** | A model that keeps failing has its circuit opened, and traffic moves to healthy models until a probe succeeds. |
| **Flight recorder and replay** | Every request's full timeline is stored in SQLite (after redaction). You can replay any request on a different model and compare the answers side by side. |
| **Chaos switches** | Break a model from the dashboard and watch traffic route around it live. |
| **Live dashboard** | An animated view of requests moving through the pipeline, a savings chart, what the router has learned, budgets, request traces and a playground. |

## Architecture

```
            ┌──────── Switchyard ──────────────────────────────────────────────┐
 your app → │ Gate → Firewall → Cache → Router ─→ model ⇄ Judge ─→ Release    │ → your app
 (OpenAI    │ auth   PII vault   semantic intent   (escalate while the          │
  format)   │ rate   injection   match    + bandit  judge fails; failover on    │
            │ budget                                errors / open circuits)    │
            └───────────────┬───────────────────────────────┬─────────────────┘
                     SQLite flight recorder          SSE event stream → dashboard
```

| File | Responsibility |
|---|---|
| `switchyard/gateway.py` | The pipeline: gate, firewall, cache, route, cascade, release |
| `switchyard/router.py` | Intent classifier and cost-aware Thompson-sampling bandit |
| `switchyard/judge.py` | Heuristic answer-quality judge |
| `switchyard/firewall.py` | Reversible PII vault and injection scorer |
| `switchyard/cache.py` | Semantic cache built on hashed embeddings |
| `switchyard/providers.py` | Mock, OpenAI-compatible and Anthropic adapters, plus chaos switches |
| `switchyard/resilience.py` | Circuit breakers and token-bucket rate limits |
| `switchyard/store.py` | SQLite traces, statistics and saved router state |
| `switchyard/main.py` | FastAPI: `/v1/*`, `/admin/*` and the dashboard |
| `dashboard/` | Plain HTML, CSS and JavaScript dashboard (no build step) |
| `config.yaml` | Models, prices, tiers, keys, budgets and thresholds |

## Run it

**Windows, one click:** double-click `start.bat`. It creates the virtual
environment the first time.

**Manually:**

```bash
python -m venv .venv
.venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python run.py
```

Open **http://127.0.0.1:8080** and press **▶ Run demo traffic**.
The interactive API docs are at **http://127.0.0.1:8080/docs**.

## Use it from code

Any OpenAI SDK works. Point it at Switchyard and use a *virtual* key:

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:8080/v1", api_key="sk-sy-demo")
r = client.chat.completions.create(model="auto",
        messages=[{"role": "user", "content": "Write a haiku about trains"}])
print(r.choices[0].message.content)
```

Or run `python examples/client_demo.py`.

| `model` value | Behaviour |
|---|---|
| `auto` | Learned cascade: the bandit picks the starting model, and the judge escalates when needed |
| `switchyard/cascade` | Always start on the cheapest model and climb |
| `<model id>` | Fixed model, with automatic failover if it errors |

| Request header | Effect |
|---|---|
| `x-switchyard-strategy: adaptive\|cascade\|fixed` | Override the routing strategy |
| `x-switchyard-cache: off` | Skip the semantic cache |

Every response includes a `switchyard` object: trace id, intent, route taken,
cost, savings compared with premium-only, judge score, PII count and injection
score. Send `{"trace_id": "...", "rating": 1 | -1}` to `POST /v1/feedback` and
the router learns from it as well.

## Add real models

Copy `.env.example` to `.env` and fill in any keys. Models marked
`enabled: auto` in `config.yaml` switch on when their key is present.
Included examples: Claude Haiku 5.5, Sonnet 5.5 and Opus 5.5 (with Anthropic
server-side refusal fallbacks), Groq Llama 3.1, Gemini Flash, and local Ollama.
To route only real traffic, set the mock models to `enabled: false`.

## Tests

```bash
python -m pytest -q
```

23 tests cover PII redaction and restoration, injection blocking, intent
classification, bandit convergence, semantic-cache paraphrase hits, judge
behaviour, cascade escalation, failover under chaos, budget slowdown then
refusal (HTTP 402), streaming, feedback and replay.

## Limitations (honest notes)

- The judge is heuristic, which makes it fast and free. A stronger setup would
  use a small LLM as the judge.
- Streaming is emulated *after* verification: a cascade has to judge the whole
  answer before releasing it.
- The admin API and dashboard have no authentication. They are meant for local
  use.
