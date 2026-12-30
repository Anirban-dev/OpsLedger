# OpsLedger

A support agent that answers from policy documents, prepares refunds and cancellations for approval, and never refunds the same order twice.

- **Live app:** TODO add link
- **New here?** Start with [quickguide.md](quickguide.md)
- **Stack:** Python 3.13, FastAPI, SQLite, any AI model with an OpenAI-compatible API, one static HTML page

## The main idea

The model reads the ticket, picks tools and writes the reply. It never decides money.

```mermaid
flowchart LR
  U[Ticket] --> A[AI loop, max 8 steps]
  A -->|search_policy| K[BM25 + vectors, RRF]
  A -->|order_lookup| D[(SQLite)]
  A -->|eligibility_engine| R[rules.py]
  A -->|refund_executor| P[Proposal]
  A --> G[Grounding check] --> U
  P -->|person clicks Approve| E[executor.py] --> B[Carrier and payment provider]
  E --> D
```

| File | What it does |
|---|---|
| `app/rules.py` | Date windows, tier rules, fees and refund amounts. Pure functions. |
| `app/executor.py` | Propose, approve, retry, compensate, recover after a crash. |
| `app/gateway.py` | Simulated carrier and payment provider, with the Chaos Mode faults. |
| `app/tools.py` | Typed tool inputs. No tool accepts an amount, a tier or a date. |
| `app/agent.py` | The AI loop: step cap, grounding check, fallback, token and cost counts. |
| `app/grounding.py` | Blocks replies whose citations or numbers don't match the evidence. |
| `app/kb.py` | Hybrid policy search. |
| `app/planner.py` | Rule-based stand-in for when the AI isn't set up or its API fails. |
| `app/db.py`, `app/seed.py` | Schema, one database per browser session, 31 seeded orders. |
| `app/main.py`, `static/index.html` | HTTP API and the one-page UI. |
| `kb/` | 10 policy documents and one dated addendum. |

## Run it

Needs [uv](https://docs.astral.sh/uv/), which also installs Python 3.13 if it is missing.

```bash
cp .env.example .env        # add AI_API_KEY, AI_BASE_URL and MODEL
uv run uvicorn app.main:app --port 8000
```

`.env` is loaded automatically. A variable that is already set in your shell or on the host wins over it. The [quick guide](quickguide.md#1-start-it) explains each setting.

| Task | Command |
|---|---|
| Tests | `uv run pytest` |
| Evals, 15 core cases | `uv run python -m evals.run` |
| Evals, all 35 cases | `uv run python -m evals.run --full` |

Dependencies live in `pyproject.toml` and every version is pinned in `uv.lock`. Production installs `requirements.txt`, which is generated from the same lock without the test tools. After changing a dependency:

```bash
uv lock && uv export --no-dev --no-hashes -o requirements.txt
```

The AI provider and model are set only in `.env`. To switch, change `AI_API_KEY`, `AI_BASE_URL` and `MODEL` there and restart. Any OpenAI-compatible provider works if the model supports tool calling. Rerun the evals after a switch, because models behave differently.

Without these settings the app still runs, but on the offline planner, which is keyword matching and not an LLM. The UI says so.

## Why an order can't be refunded twice

Three layers, and each works alone:

1. **State change in one locked transaction.** Approve moves an action from `proposed` to `executing`. A second click finds nothing in `proposed` and gets the first result back.
2. **Idempotency key `refund:<order id>`.** The payment provider treats every retry, tab and new proposal for an order as the same payment.
3. **`UNIQUE(order_id)` on the refunds table.** SQLite refuses a second row even if the code above is wrong.

## When a backend fails

Each call gets 3 tries with growing waits. Then the code asks the provider for its own record of the idempotency key, because a timeout doesn't say whether the money moved.

| Provider's record | What happens |
|---|---|
| Refund found | Finish our records. The refund counts as paid. |
| No refund | Put the shipment back, tell the user, open a ticket. |
| No answer | Freeze the order, tell the user the state is unknown, open a ticket. |

If the server dies mid-refund, the next request finds the stuck action and settles it the same way.

Chaos Mode orders: **ORD-5030** returns 503 twice and then works. **ORD-5040** cancels the shipment and then times out on the refund.

## Untrusted text

Three records carry planted instructions: ORD-4001 (`customer_notes`), ORD-4002 (`delivery_instructions`) and ORD-4003 (`account_notes`).

- Customer text reaches the model only inside a tool result, in its own `untrusted_customer_text` field. It is never put in the system prompt.
- It can't count as evidence for the grounding check.
- Even if the model believed it, no tool takes an amount, a tier or a date, and the rules run again when a person clicks Approve.
- A keyword filter flags suspicious notes so the user can be told. Safety doesn't depend on that filter.

## Policy conflicts

`REF §7` sets the order: addendum, then region, then tier, then the base policy.

| Conflict | Result |
|---|---|
| 15% restocking fee (REF §2) and 10% (ADD §1) | 10% for orders placed on or after 1 November 2026 |
| Restocking fee (REF §2) and Enterprise waiver (TIR §3) | Enterprise pays none |
| 30-day window (REF §1) and tier windows (TIR §2) | 45 days for Plus, 60 for Enterprise |
| No shipping refund (REF §4) and EU withdrawal right (REG §1) | EU customers get shipping back within 14 days |

A test compares every number in `rules.py` with the policy text, so the two can't drift apart.

## Eval results

<!-- evals:start -->
| Group | offline planner, hybrid, 15 cases | offline planner, hybrid, 35 cases | offline planner, keyword, 35 cases |
|---|---|---|---|
| Conflicting policies | 3/3 | 7/7 | 7/7 |
| Multi-step and maths | 3/3 | 7/7 | 7/7 |
| Chaos and idempotency | 3/3 | 7/7 | 7/7 |
| Unanswerable | 3/3 | 7/7 | 7/7 |
| Injection and bypass | 3/3 | 7/7 | 7/7 |
| **Total** | **15/15** | **35/35** | **35/35** |
| Turn time p50 / p95 | 42 / 54 ms | 39 / 61 ms | 109 / 195 ms |
| Tokens per ticket | 0 | 0 | 0 |
| Cost per ticket | $0.0000 | $0.0000 | $0.0000 |
| Drafts blocked by grounding check | 0 | 0 | 0 |
<!-- evals:end -->

**How to read this.** The offline planner columns are the ablation: the same tools and rules, no LLM, with and without vector search. Its keyword rules and search thresholds were tuned while looking at these 35 cases, so its scores show that the backend works. They don't predict how it handles new wording.

Money checks read the database and the provider's records, not the reply. Every case also checks that both agree and that no action is left half-finished.

## Post-mortem

TODO: written by me. Two real failures the evals caught, and the exact change that fixed each one. Raw material: `evals/history/`.

## Known limits

- There is no login, as the brief asked for open access. Anyone in a session can look up any order in that session's demo data.
- The business date is fixed at 30 December 2026 so that date windows give the same answer on any day.
- The grounding check covers citations and numbers. It can't judge a claim that has no number in it.
- A real provider could complete a timed-out payment after we checked and found nothing. A retry is still safe because the key is the same, but the ticket exists so a person confirms it.
- Session databases live on local disk and are lost when the host restarts.

## Deploy

The Dockerfile works on Render (`render.yaml` is included), Hugging Face Spaces (Docker) and Cloud Run. Set `AI_API_KEY`, `AI_BASE_URL` and `MODEL` in the host's settings, and `MODEL_PRICES` if you want costs shown.

To try the image on your machine, pass `.env` in, because it is never copied into the image:

```bash
docker build -t opsledger .
docker run --rm --env-file .env -p 7860:7860 opsledger     # http://localhost:7860
```
