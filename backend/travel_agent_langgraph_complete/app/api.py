import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from langchain_core.messages import HumanMessage
from langgraph.types import Command
from pydantic import BaseModel, Field

from .config import CORS_ORIGINS, IS_DEV
from .graph import shutdown, startup

log = logging.getLogger("waypoint.travel_agent")

try:
    from app import auth as wp_auth
    from app import ratelimit as wp_ratelimit
    from app import security as wp_security
    from app.db import session_scope as wp_session_scope
    from app.models import ChatThread as WpChatThread
except ImportError:
    wp_auth = None
    wp_ratelimit = None
    wp_security = None
    wp_session_scope = None
    WpChatThread = None


def _rate_dep(bucket: str, limit: int, window: int = 60):
    if wp_ratelimit is not None:
        return wp_ratelimit.rate_limit(bucket, limit, window)

    def _noop() -> None:
        return None

    return _noop


def _require_member_id(
    request: Request,
    authorization: str | None = Header(default=None),
    x_dev_member_id: str | None = Header(default=None),
) -> str:
    if wp_auth is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return wp_auth.current_member_id(request, authorization, x_dev_member_id)


class ChatRequest(BaseModel):
    thread_id: str = Field(min_length=1, max_length=200)
    message: str = Field(min_length=1, max_length=20_000)
    reply_language: str | None = None
    extracted_entities: dict[str, Any] | None = None


class ResumeRequest(BaseModel):
    thread_id: str = Field(min_length=1, max_length=200)
    decision: dict[str, Any]


@asynccontextmanager
async def lifespan(_: FastAPI):
    await startup()
    try:
        yield
    finally:
        await shutdown()


app = FastAPI(
    title="Waypoint Travel Agent API",
    version="1.0.0",
    description="Async, durable, human-approved travel planning API.",
    lifespan=lifespan,
    docs_url="/docs" if IS_DEV else None,
    redoc_url="/redoc" if IS_DEV else None,
    openapi_url="/openapi.json" if IS_DEV else None,
    dependencies=[Depends(_require_member_id)],
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["POST", "GET", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Dev-Member-Id"],
)
if wp_security is not None:
    app.add_middleware(wp_security.SecurityHeadersMiddleware)
    wp_security.install_generic_error_handler(app)
else:
    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        log.exception("Travel agent error on %s %s", request.method, request.url.path, exc_info=exc)
        return JSONResponse(status_code=500, content={"detail": "Something went wrong. Please try again."})


def _sse(event: str, payload: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, default=str)}\n\n"


async def _stream(thread_id: str, input_data: Any) -> AsyncIterator[str]:
    graph = await startup()
    config = {"configurable": {"thread_id": thread_id}}
    try:
        async for event in graph.astream_events(input_data, config=config, version="v2"):
            event_name = event.get("event", "")
            if event_name == "on_chat_model_stream":
                chunk = event.get("data", {}).get("chunk")
                content = getattr(chunk, "content", None)
                if content:
                    yield _sse("token", {"content": content})
            elif event_name in {"on_chain_start", "on_chain_end", "on_tool_start", "on_tool_end"}:
                yield _sse("progress", {
                    "event": event_name,
                    "name": event.get("name"),
                })
        snapshot = await graph.aget_state(config)
        interrupts = [
            item.value for task in snapshot.tasks for item in task.interrupts
        ]
        if interrupts:
            yield _sse("interrupt", {"payload": interrupts[0]})
        else:
            yield _sse("complete", {"state": snapshot.values})
    except Exception as exc:
        log.exception("Travel agent stream error for thread %s", thread_id, exc_info=exc)
        yield _sse("error", {"message": "Unable to process your travel request right now. Please try again."})


@app.post("/chat", dependencies=[Depends(_rate_dep("travel_agent_chat", 15, 60))])
async def chat(request: ChatRequest, member_id: str = Depends(_require_member_id)) -> StreamingResponse:
    if wp_auth is not None and wp_session_scope is not None:
        with wp_session_scope() as s:
            wp_auth.bind_or_check_thread(s, request.thread_id, member_id)
    return StreamingResponse(
        _stream(
            request.thread_id,
            {
                "user_message": request.message,
                "reply_language": request.reply_language or "en-IN",
                "extracted_entities": request.extracted_entities or {},
                "messages": [HumanMessage(content=request.message)],
            },
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/resume", dependencies=[Depends(_rate_dep("travel_agent_resume", 15, 60))])
async def resume(request: ResumeRequest, member_id: str = Depends(_require_member_id)) -> StreamingResponse:
    if wp_auth is not None and wp_session_scope is not None and WpChatThread is not None:
        with wp_session_scope() as s:
            wp_auth.require_owned(s, WpChatThread, request.thread_id, member_id, "Unknown thread")
    graph = await startup()
    snapshot = await graph.aget_state(
        {"configurable": {"thread_id": request.thread_id}}
    )
    if not any(task.interrupts for task in snapshot.tasks):
        raise HTTPException(status_code=409, detail="Thread is not awaiting human approval")
    return StreamingResponse(
        _stream(request.thread_id, Command(resume=request.decision)),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/state/{thread_id}")
async def state(thread_id: str, member_id: str = Depends(_require_member_id)) -> dict[str, Any]:
    if wp_auth is not None and wp_session_scope is not None and WpChatThread is not None:
        with wp_session_scope() as s:
            wp_auth.require_owned(s, WpChatThread, thread_id, member_id, "Unknown thread")
    graph = await startup()
    snapshot = await graph.aget_state({"configurable": {"thread_id": thread_id}})
    interrupts = [item.value for task in snapshot.tasks for item in task.interrupts]
    return {"values": snapshot.values, "interrupts": interrupts}
