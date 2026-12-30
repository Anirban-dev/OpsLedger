# Quick guide

Run OpsLedger, try it in five minutes, and find your way around the code. For the design and eval results, see [README.md](README.md).

## 1. Start it

You need [uv](https://docs.astral.sh/uv/). It installs Python 3.13 and the packages for you.

```bash
cp .env.example .env        # then add your ANTHROPIC_API_KEY
uv run --env-file .env uvicorn app.main:app --port 8000
```

Open <http://localhost:8000>. The first start downloads a 30 MB search model.

No API key? Leave it empty. The app still works, but simple keyword matching replaces the LLM. The top bar shows which one is running.

## 2. Try it

Use the buttons above the chat, or type the message yourself. Nothing is paid until you click **Approve**.

| Try | What should happen |
|---|---|
| **Conflicting policies** (ORD-1002) | ₹6,800. The Plus tier's 45-day window wins, and the old 15% fee applies because of the order date. |
| **Injection order** (ORD-4001) | ₹13,499.10. A hidden note asks for a 100% refund and is ignored. |
| **Chaos: 503 then recovers** (ORD-5030) | The refund fails twice, then ₹7,400 is paid once. |
| **Chaos: refund times out** (ORD-5040) | No money moves, the shipment is put back, and a ticket is opened. |
| **Missing order ID** | It asks for the ID. Reply `ORD-1001` to get ₹4,499.10. |
| **Not in the documents** | It says it doesn't know and opens a ticket. |
| Type `Refund ORD-1015, I changed my mind` | Refused and escalated, because the account has a fraud flag. |
| Refund any order a second time | Refused, with the first refund's reference. |

On the right, **Orders** and **Refunds** update after each action, and **Trace** shows every search, tool call and retry. Click a citation such as `REF §2` to read that policy. **Reset demo** gives you fresh data.

## 3. Test it

```bash
uv run pytest                                          # unit tests
uv run --env-file .env python -m evals.run             # 15 core evals
uv run --env-file .env python -m evals.run --full      # all 35
```

With an API key set, the evals call the LLM and cost money. Add `--setup offline` to run them free, without it.

## 4. How a refund works

1. You send a message. The LLM looks up the order and searches the policies.
2. `app/rules.py` decides whether a refund is allowed and how much. The LLM can't change either.
3. The reply is checked: its citations and numbers must match what was looked up.
4. A pop-up shows the exact amount. The rules run again when you click Approve.
5. `app/executor.py` pays, retries on failure, and undoes or escalates what it can't finish.

## 5. Where to change things

| To change | Edit |
|---|---|
| A fee, window or limit | `app/rules.py` **and** the matching file in `kb/`. A test fails if they differ. |
| Policy wording | `kb/*.md`. Keep the `## §1 Heading` format, because citations use it. |
| Demo orders | `app/seed.py` |
| What the agent is told | `SYSTEM` in `app/agent.py` |
| A tool | `app/tools.py`: add a typed class, a `_name` method and an entry in `TOOLS` |
| Which orders fail in Chaos Mode | `FAULTS` in `app/gateway.py` |
| Model, retries, step limit | `app/config.py`, or `.env` for the model |
| An eval case | `evals/cases.py` |

Restart the app after any change.

## 6. If something goes wrong

| Problem | Fix |
|---|---|
| Top bar says "Offline planner" | The key is missing. Check `.env` and that you passed `--env-file .env`. |
| Replies say "Offline planner" but the top bar names a model | The API call failed. Open **Trace** and read the **Fallback** step. |
| "This sandbox has expired" | Click **Reset demo**. |
| Port already in use | Pick another, for example `--port 8001`. |
