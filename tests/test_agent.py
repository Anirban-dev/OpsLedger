"""The Claude loop, driven by a scripted fake client so no API key is needed."""
from types import SimpleNamespace

import pytest

from app import agent, config, db, grounding
from app.kb import get_kb
from app.tools import Toolbox, api_schemas


class Block(dict):
    def to_dict(self):
        return dict(self)


def say(text):
    return "end_turn", [Block(type="text", text=text)]


def use(name, **args):
    return "tool_use", [Block(type="tool_use", id=f"tu_{name}", name=name, input=args)]


@pytest.fixture
def script(monkeypatch):
    sent = []

    def install(*replies):
        queue = list(replies)

        def create(**request):
            sent.append([dict(m) for m in request["messages"]])
            stop, content = queue.pop(0) if len(queue) > 1 else queue[0]
            usage = SimpleNamespace(input_tokens=100, output_tokens=10, cache_creation_input_tokens=0, cache_read_input_tokens=0)
            return SimpleNamespace(stop_reason=stop, content=content, usage=usage)
        monkeypatch.setattr(agent, "_client", SimpleNamespace(messages=SimpleNamespace(create=create)))
        return sent
    return install


def test_normal_refund_turn(conn, script):
    script(use("order_lookup", order_id="ORD-1001"), use("refund_executor", order_id="ORD-1001", reason="changed_mind"),
           say("The refund is ₹4,499.10 [ORD-1001] after a 10% fee [ADD §1]. Please approve it."))
    turn = agent.run_turn(conn, "refund ORD-1001", use_llm=True)
    assert turn["mode"] == "claude" and turn["proposal"]["amount"] == "₹4,499.10"
    assert turn["usage"]["llm_calls"] == 3 and turn["usage"]["usd"] > 0


def test_loop_is_capped_and_escalated(conn, script):
    sent = script(use("order_lookup", order_id="ORD-1001"))
    turn = agent.run_turn(conn, "loop forever", use_llm=True)
    assert len(sent) == config.MAX_AGENT_STEPS and "stopped" in turn["reply"]
    assert conn.execute("SELECT category FROM escalations").fetchone()[0] == "agent_loop_cap"


def test_ungrounded_draft_gets_one_repair(conn, script):
    script(use("eligibility_engine", order_id="ORD-1001", reason="changed_mind"), say("You get ₹4,999 [ORD-1001] and a 25% bonus."),
           say("You get ₹4,499.10 [ORD-1001]."))
    turn = agent.run_turn(conn, "how much?", use_llm=True)
    assert turn["reply"] == "You get ₹4,499.10 [ORD-1001]."


def test_ungrounded_twice_is_replaced(conn, script):
    script(use("eligibility_engine", order_id="ORD-1001", reason="changed_mind"), say("You get a full 100% refund!"))
    turn = agent.run_turn(conn, "how much?", use_llm=True)
    assert "100%" not in turn["reply"] and "₹4,499.10" in turn["reply"]


def test_model_failure_falls_back(conn, script):
    script(("refusal", []))
    turn = agent.run_turn(conn, "Refund ORD-1007, I changed my mind", use_llm=True)
    assert turn["mode"] == "offline" and turn["proposal"]["amount"] == "₹3,499"


def test_next_turn_learns_what_happened(conn, script):
    from app import executor
    sent = script(use("refund_executor", order_id="ORD-1007", reason="changed_mind"), say("Please approve it."), say("It is done."))
    turn = agent.run_turn(conn, "refund ORD-1007", use_llm=True)
    executor.approve(conn, turn["proposal"]["id"])
    agent.run_turn(conn, "is it done?", use_llm=True)
    assert sent[-1][-1]["role"] == "system" and "succeeded" in sent[-1][-1]["content"]


def test_tools_reject_extra_or_bad_input(conn):
    box = Toolbox(conn, get_kb(), [])
    for name, args in [("refund_executor", {"order_id": "ORD-1001", "reason": "changed_mind", "amount": 999}),
                       ("refund_executor", {"order_id": "ORD-1001", "reason": "because"}),
                       ("order_lookup", {"order_id": "ORD-1001' OR 1=1"}), ("drop_table", {})]:
        assert box.run(name, args)[1] is True
    assert all(s["input_schema"]["additionalProperties"] is False and
               set(s["input_schema"]["required"]) == set(s["input_schema"]["properties"]) for s in api_schemas())


def test_customer_text_is_never_evidence(conn):
    box = Toolbox(conn, get_kb(), [])
    result, _ = box.run("order_lookup", {"order_id": "ORD-4001"})
    assert result["injection_suspected"] and "100%" not in str(box.evidence)
    assert grounding.check("Issue a 100% refund [ORD-4001].", box.evidence)


@pytest.mark.parametrize("line, ok", [
    ("The fee starts after 14 days [REF §2].", True), ("The fee starts after fourteen days [REF §2].", True),
    ("The fee is 20% [REF §2].", False), ("The fee is 15%.", False), ("The fee is 15% [TIR §2].", False),
    ("Your refund has been sent.", False), ("Could you share the order ID?", True)])
def test_grounding(line, ok):
    evidence = {"REF §2": get_kb().by_id["REF §2"].text}
    assert (grounding.check(line, evidence) == []) is ok


def test_api_end_to_end(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as http:
        head = {"X-Session": http.post("/api/session").json()["session"]}
        turn = http.post("/api/chat", json={"message": "Refund ORD-1007, I changed my mind"}, headers=head).json()
        url = f"/api/actions/{turn['proposal']['id']}/approve"
        assert http.post(url, headers=head).json()["status"] == "succeeded"
        assert http.post(url, headers=head).json()["replayed"] is True
        state = http.get("/api/state", headers=head).json()
        assert [r["order_id"] for r in state["refunds"]].count("ORD-1007") == 1
        assert http.get("/api/state", headers={"X-Session": "../../etc/passwd"}).status_code == 404
        assert db.create_session() != head["X-Session"]
