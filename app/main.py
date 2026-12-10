"""Night Watch reference service: GET /health, POST /decide.

Run with ONE worker process (all night state lives in memory):
    uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
"""
import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import llm_guard as guard
from .session import Session
from .validation import Invalid, validate_shape

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("nightwatch")

SESSIONS: dict[str, Session] = {}
IDLE_EVICT_S = 3 * 3600


async def _evict_idle():
    while True:
        await asyncio.sleep(600)
        now = time.monotonic()
        for sid in [s for s, sess in SESSIONS.items()
                    if now - sess.last_activity > IDLE_EVICT_S and not sess.pending]:
            SESSIONS.pop(sid, None)


@asynccontextmanager
async def lifespan(_app):
    task = asyncio.create_task(_evict_idle())
    yield
    task.cancel()


app = FastAPI(title="Night Watch", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/")
async def index():
    return {
        "service": "Night Watch: real-time fraud rule engine (RUET CSE Fest 2K27, Byte City AI Hackathon)",
        "status": "ok",
        "endpoints": {"GET /health": "liveness", "POST /decide": "one event in, one decision out"},
        "source": "https://github.com/Hephalis/ruet_hackathon",
    }


@app.get("/health")
async def health():
    return {"status": "ok"}


def _not_json(token):
    raise ValueError(f"{token} is not valid JSON")


@app.post("/decide")
async def decide(request: Request):
    # Caddy replaces any client-sent X-Forwarded-For with the real address; used only for model-call limits.
    fwd = request.headers.get("x-forwarded-for", "")
    guard.current_client.set(fwd.split(",")[0].strip() or (request.client.host if request.client else None))
    raw = await request.body()
    try:
        ev = json.loads(raw, parse_constant=_not_json)  # NaN / Infinity are not JSON
    except (ValueError, RecursionError):  # JSONDecodeError and UnicodeDecodeError are ValueErrors
        return JSONResponse({"error": "MALFORMED_JSON"}, status_code=400)
    try:
        validate_shape(ev)
        session = SESSIONS.get(ev["session_id"])
        if session is None:
            if ev["type"] != "SESSION_START":
                raise Invalid("UNKNOWN_SESSION")
            session = SESSIONS[ev["session_id"]] = Session(ev)
        status, body = await session.submit(ev)
    except Invalid as e:
        status, body = e.status, {"error": e.code}
    return JSONResponse(body, status_code=status)
