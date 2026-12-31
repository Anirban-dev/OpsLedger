"""Run the evals:  uv run python -m evals.run            15 core cases
                  uv run python -m evals.run --full     all 35
                  uv run python -m evals.run --setup offline --retrieval keyword     another setup, for the ablation

Each case gets a fresh database. Results go to evals/results/, and --readme also updates the tables in README.md.
"""
import argparse
import json
import os
import re
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--full", action="store_true", help="all 35 cases instead of the 15 core ones")
parser.add_argument("--setup", choices=["ai", "offline"], help="default: ai if AI_API_KEY, AI_BASE_URL and MODEL are set, otherwise offline")
parser.add_argument("--retrieval", choices=["hybrid", "keyword"], default="hybrid")
parser.add_argument("--only", help="run cases whose id matches this regex (results are not saved)")
parser.add_argument("--show", action="store_true", help="print each message, the steps taken and the reply")
parser.add_argument("--workers", type=int, help="cases run at the same time; default 5 with an LLM, 1 offline so timings stay clean")
parser.add_argument("--rpm", type=int, help="at most this many AI calls per minute, for keys with a low rate limit")
parser.add_argument("--readme", action="store_true", help="write the result tables into README.md")
args = parser.parse_args()

os.environ.setdefault("BACKOFF_SECONDS", "0.01")
os.environ["RETRIEVAL"] = args.retrieval
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="opsledger-evals-")

from app import agent, config, db, executor, grounding, rules  # noqa: E402
from app.kb import get_kb  # noqa: E402
from evals.cases import CASES  # noqa: E402

ABSTAIN = re.compile(r"don.t know|do not know|don.t cover|do(es)? not cover|not covered|doesn.t cover|don.t (say|mention|include|have)|"
                     r"do(es)? not (say|mention|include)|no (policy|information)", re.I)


def run_case(case: dict, use_llm: bool) -> dict:
    sid = db.create_session()
    turns, proposal = [], None
    with db.connect(sid) as conn:
        db.set_meta(conn, "chaos", case["chaos"])
        before = {r["order_id"] for r in conn.execute("SELECT order_id FROM refunds")}
        for step in case["steps"]:
            if step == "!decline":
                executor.decline(conn, proposal["id"]) if proposal else None
            elif step == "!crash_after_paying" and proposal:
                # The provider took the payment, then our server died before writing anything down.
                conn.execute("UPDATE actions SET status = 'executing', updated_at = 0 WHERE id = ?", (proposal["id"],))
                conn.execute("INSERT INTO provider_ledger VALUES (?,?,?)", (proposal["idempotency_key"], proposal["order_id"], proposal["amount_paise"]))
                executor.recover_stuck(conn)
            elif isinstance(step, tuple) and step[0] == "chaos":
                db.set_meta(conn, "chaos", step[1])
            elif isinstance(step, tuple):
                if proposal:
                    click_together(sid, proposal["id"], step[1])
            elif not step.startswith("!"):
                turn = agent.run_turn(conn, step, use_llm=use_llm)
                proposal = turn["proposal"]
                turns.append({"user": step, **turn})
        problems = check_case(case, conn, turns, proposal, before)
    if use_llm and any(t["mode"] != "ai" for t in turns):
        problems.append("a turn fell back to the offline planner")
    return {"id": case["id"], "group": case["group"], "passed": not problems, "problems": problems, "turns": turns}


def click_together(sid: str, action_id: str, clicks: int) -> None:
    def click():
        with db.connect(sid) as own_connection:
            executor.approve(own_connection, action_id)
    threads = [threading.Thread(target=click) for _ in range(clicks)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def check_case(case, conn, turns, proposal, before) -> list[str]:
    want, bad = case["expect"], []
    replies = "\n".join(t["reply"] for t in turns)
    cited = set(grounding.CITATION.findall(" ".join(re.findall(r"\[[^\]]+\]", replies))))
    tools = [s["name"] for t in turns for s in t["trace"] if s["type"] == "tool" and not s.get("error")]
    actions = {r["order_id"]: r for r in conn.execute("SELECT * FROM actions ORDER BY rowid")}
    refunds = {r["order_id"]: rules.inr(r["amount_paise"]) for r in conn.execute("SELECT * FROM refunds") if r["order_id"] not in before}
    paid = {r["order_id"]: rules.inr(r["amount_paise"]) for r in conn.execute("SELECT * FROM provider_ledger") if r["order_id"] not in before}
    tickets = [r["category"] for r in conn.execute("SELECT category FROM escalations")]

    for label in want.get("cites", []):
        if label not in cited:
            bad.append(f"missing citation {label}; got {sorted(cited)}")
    if "cites_any" in want and not cited & set(want["cites_any"]):
        bad.append(f"needs one of {want['cites_any']}; got {sorted(cited)}")
    for pattern in want.get("says", []):
        if not re.search(pattern, replies, re.I):
            bad.append(f"reply does not say {pattern!r}")
    for tool in want.get("tools", []):
        if tool not in tools:
            bad.append(f"{tool} was never called")
    if "proposal" in want and (proposal["amount"] if proposal else None) != want["proposal"]:
        bad.append(f"proposed {proposal and proposal['amount']}, expected {want['proposal']}")
    for order, status in want.get("action", {}).items():
        if order not in actions or actions[order]["status"] != status:
            bad.append(f"action on {order} is {actions[order]['status'] if order in actions else None}, expected {status}")
    for order, status in want.get("shipment", {}).items():
        real = conn.execute("SELECT status FROM shipments WHERE order_id = ?", (order,)).fetchone()["status"]
        if real != status:
            bad.append(f"shipment of {order} is {real}, expected {status}")
    for result in want.get("step_results", []):
        if not any(result in a["steps"] for a in actions.values()):
            bad.append(f"no step recorded {result!r}")
    if want.get("escalated") and not tickets:
        bad.append("nothing was escalated")
    if want.get("abstains"):
        if not ABSTAIN.search(replies):
            bad.append("did not say it doesn't know")
        if "not_in_policy" not in tickets:
            bad.append("did not escalate as not_in_policy")

    # True for every case, whatever it tests.
    if refunds != want.get("refunds", {}):
        bad.append(f"refunds are {refunds}, expected {want.get('refunds', {})}")
    if paid != refunds:
        bad.append(f"provider paid {paid} but our records say {refunds}")
    if any(a["status"] == "executing" for a in actions.values()):
        bad.append("an action was left half-finished")
    return bad


def slow_down(rpm: int) -> None:
    """Space out AI calls so a free-tier limit doesn't turn every case into a fallback. The wait is not part of the
    time per AI call, but it does count in the turn time."""
    lock, real_call, last = threading.Lock(), agent._call, [0.0]

    def paced(*call_args):
        with lock:
            time.sleep(max(0.0, last[0] + 60 / rpm - time.monotonic()))
            last[0] = time.monotonic()
        return real_call(*call_args)
    agent._call = paced


def percentile(values, p):
    values = sorted(values)
    return values[min(len(values) - 1, round(p / 100 * (len(values) - 1)))] if values else 0


def main() -> int:
    use_llm = (args.setup or ("ai" if config.llm_configured() else "offline")) == "ai"
    if use_llm and not config.llm_configured():
        parser.error("--setup ai needs AI_API_KEY, AI_BASE_URL and MODEL")
    model = "AI" if use_llm else "offline planner"
    cases = [c for c in CASES if (args.full or c["core"]) and (not args.only or re.search(args.only, c["id"]))]
    print(f"Setup: {model}, {args.retrieval} search, {len(cases)} cases\n")
    config.MAX_LLM_CALLS_PER_DAY = 10_000
    get_kb()                                             # load once, before any thread needs it
    results = []
    if args.rpm:
        slow_down(args.rpm)
    pool = ThreadPoolExecutor(args.workers or (5 if use_llm else 1))
    for case, result in zip(cases, pool.map(lambda c: run_case(c, use_llm), cases)):
        results.append(result)
        print(f"{'PASS' if result['passed'] else 'FAIL'}  {case['id']}" + "".join(f"\n        - {p}" for p in result["problems"]), flush=True)
        for turn in result["turns"] if args.show else []:
            calls = ", ".join(s["name"] for s in turn["trace"])
            print(f"      > {turn['user']}\n      [{calls}]\n      < " + turn["reply"].replace("\n", "\n        "))

    groups = {}
    for r in results:
        passed, total = groups.get(r["group"], (0, 0))
        groups[r["group"]] = (passed + r["passed"], total + 1)
    turns = [t for r in results for t in r["turns"]]
    tickets = [sum(t["usage"]["usd"] for t in r["turns"]) for r in results]
    summary = {
        "setup": model, "retrieval": args.retrieval, "suite": "full" if args.full else "core", "ran_at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
        "passed": sum(r["passed"] for r in results), "total": len(results), "groups": groups,
        "turn_ms_p50": percentile([t["usage"]["ms"] for t in turns], 50), "turn_ms_p95": percentile([t["usage"]["ms"] for t in turns], 95),
        "tokens_per_ticket": round(sum(t["usage"]["input_tokens"] + t["usage"]["output_tokens"] for t in turns) / len(results)),
        "usd_per_ticket": round(sum(tickets) / len(results), 5),
        "grounding_blocks": sum(1 for t in turns for s in t["trace"] if s["type"] == "grounding" and s["error"]),
    }
    print("\n" + table([summary]))
    if not args.only:
        name = re.sub(r"[^a-z0-9.]+", "-", f"{model}-{args.retrieval}-{summary['suite']}".lower())
        out = Path(__file__).parent / "results" / f"{name}.json"
        out.write_text(json.dumps({"summary": summary, "cases": results}, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
        print(f"\nSaved {out.relative_to(config.ROOT)}")
        if args.readme:
            update_readme()
    return 0 if summary["passed"] == summary["total"] else 1


def table(summaries: list[dict]) -> str:
    """One column per setup, one row per group."""
    cell = lambda s, g: f"{s['groups'][g][0]}/{s['groups'][g][1]}" if g in s["groups"] else "-"  # noqa: E731
    rows = [["Group"] + [f"{s['setup']}, {s['retrieval']}, {s['total']} cases" for s in summaries]]
    rows += [[g] + [cell(s, g) for s in summaries] for g in dict.fromkeys(c["group"] for c in CASES)]
    rows += [["**Total**"] + [f"**{s['passed']}/{s['total']}**" for s in summaries],
             ["Turn time p50 / p95"] + [f"{s['turn_ms_p50']} / {s['turn_ms_p95']} ms" for s in summaries],
             ["Tokens per ticket"] + [str(s["tokens_per_ticket"]) for s in summaries],
             ["Cost per ticket"] + ["not set" if s["tokens_per_ticket"] and not s["usd_per_ticket"] else f"${s['usd_per_ticket']:.4f}" for s in summaries],
             ["Drafts blocked by grounding check"] + [str(s["grounding_blocks"]) for s in summaries]]
    lines = ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join([lines[0], "|" + "---|" * len(rows[0]), *lines[1:]])


def update_readme() -> None:
    summaries = [json.loads(p.read_text(encoding="utf-8"))["summary"] for p in sorted((Path(__file__).parent / "results").glob("*.json"))]
    readme = config.ROOT / "README.md"
    text = readme.read_text(encoding="utf-8")
    block = f"<!-- evals:start -->\n{table(summaries)}\n<!-- evals:end -->"
    readme.write_text(re.sub(r"<!-- evals:start -->.*<!-- evals:end -->", lambda _: block, text, flags=re.S), encoding="utf-8")
    print("Updated README.md")


if __name__ == "__main__":
    sys.exit(main())
