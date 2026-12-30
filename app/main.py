"""HTTP API. The browser sends its session ID in a header, so the app also works inside an iframe."""
import threading
from collections import defaultdict
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from . import agent, config, db, executor, rules
from .gateway import FAULTS
from .kb import get_kb


@asynccontextmanager
async def lifespan(_: FastAPI):
    get_kb()                                             # load the embedding model before the first request
    (config.DATA_DIR / "template.db").unlink(missing_ok=True)   # rebuild the seed data on each start
    yield


app = FastAPI(title="OpsLedger", lifespan=lifespan)
_chat_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)


class Chat(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


class Chaos(BaseModel):
    on: bool


@app.exception_handler(KeyError)
def missing(_: Request, error: KeyError):
    return JSONResponse({"detail": str(error.args[0])}, status_code=404)


@app.get("/")
def page():
    return FileResponse(config.ROOT / "static" / "index.html")


@app.get("/health")
def health():
    return {"ok": True, "mode": "claude" if config.llm_configured() else "offline", "retrieval": config.RETRIEVAL}


@app.get("/api/policies")
def policies():
    return [s.__dict__ for s in get_kb().sections]


@app.post("/api/session")
def new_session():
    return {"session": db.create_session()}


@app.get("/api/state")
def state(x_session: str = Header()):
    with db.connect(x_session) as conn:
        executor.recover_stuck(conn)
        orders = [{**dict(r), "paid": rules.inr(r["item_paise"] + r["shipping_paise"])} for r in conn.execute(
            """SELECT o.id, a.name AS customer, a.tier, o.item, o.item_paise, o.shipping_paise, o.status,
                      s.status AS shipment, s.delivered_date FROM orders o JOIN accounts a ON a.id = o.account_id
               JOIN shipments s ON s.order_id = o.id ORDER BY o.id""")]
        refunds = [{**dict(r), "amount": rules.inr(r["amount_paise"])} for r in
                   conn.execute("SELECT * FROM refunds ORDER BY rowid DESC")]
        actions = [executor.get_action(conn, r["id"]) for r in conn.execute("SELECT id FROM actions ORDER BY rowid DESC")]
        return {"orders": orders, "refunds": refunds, "actions": actions,
                "escalations": [dict(r) for r in conn.execute("SELECT * FROM escalations ORDER BY rowid DESC")],
                "chaos": db.get_meta(conn, "chaos", False), "chaos_orders": FAULTS, "today": config.TODAY.isoformat(),
                "mode": "claude" if config.llm_configured() else "offline", "model": config.MODEL}


@app.post("/api/chat")
def chat(body: Chat, x_session: str = Header()):
    with db.connect(x_session) as conn:                  # rejects unknown sessions first
        lock = _chat_locks[x_session]
        if not lock.acquire(blocking=False):
            raise HTTPException(409, "Still answering your last message.")
        try:
            executor.recover_stuck(conn)
            return agent.run_turn(conn, body.message)
        finally:
            lock.release()


@app.post("/api/actions/{action_id}/approve")
def approve(action_id: str, x_session: str = Header()):
    with db.connect(x_session) as conn:
        return executor.approve(conn, action_id)


@app.post("/api/actions/{action_id}/decline")
def decline(action_id: str, x_session: str = Header()):
    with db.connect(x_session) as conn:
        return executor.decline(conn, action_id)


@app.post("/api/chaos")
def chaos(body: Chaos, x_session: str = Header()):
    with db.connect(x_session) as conn:
        db.set_meta(conn, "chaos", body.on)
        return {"chaos": body.on}
