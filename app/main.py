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


app = FastAPI(title="Night Watch reference", lifespan=lifespan)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        ev = json.loads(raw)
        validate_shape(ev)
        session = SESSIONS.get(ev["session_id"])
        if session is None:
            if ev["type"] != "SESSION_START":
                raise Invalid("UNKNOWN_SESSION")
            session = SESSIONS[ev["session_id"]] = Session(ev)
        status, body = await session.submit(ev)
    except (json.JSONDecodeError, UnicodeDecodeError):
        status, body = 400, {"error": "MALFORMED_JSON"}
    except Invalid as e:
        status, body = e.status, {"error": e.code}
    return JSONResponse(body, status_code=status)
