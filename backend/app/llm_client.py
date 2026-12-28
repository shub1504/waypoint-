"""Shared Gemini LLM client cache, transient retry/backoff, and secondary model fallback."""
from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from typing import Awaitable, Callable, TypeVar

from app import config

log = logging.getLogger("waypoint.llm")

T = TypeVar("T")
_LLM_CACHE: dict[tuple[str, float], object] = {}


def sanitize_log_error(exc: BaseException | str) -> str:
    """Strip potential API keys or bearer tokens from exception text before logging."""
    msg = str(exc or "")
    msg = re.sub(r"AIza[0-9A-Za-z_\-]{10,}", "AIza***", msg)
    msg = re.sub(r"(?i)(bearer\s+)[0-9A-Za-z._\-]+", r"\1***", msg)
    msg = re.sub(r"(?i)(api[_-]?key[\"':=\s]+)[0-9A-Za-z._\-]+", r"\1***", msg)
    return msg


def is_permanent_auth_error(exc: BaseException) -> bool:
    """Return True for non-retryable auth/config errors (401, 403, invalid API key)."""
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if status in (400, 401, 403, 404):
        # 404 on a model name could fallback, so only treat 401/403 as permanent auth
        if status in (401, 403):
            return True
    msg = str(exc).lower()
    auth_markers = (
        "401",
        "403",
        "api_key_invalid",
        "api key not valid",
        "invalid api key",
        "permission_denied",
        "permission denied",
        "unauthenticated",
        "unauthorized",
    )
    return any(m in msg for m in auth_markers)


def is_transient_gemini_error(exc: BaseException) -> bool:
    """Return True for transient errors worth retrying (503, 429, timeouts, network)."""
    if is_permanent_auth_error(exc):
        return False
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if status in (429, 500, 502, 503, 504):
        return True
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError)):
        return True
    msg = str(exc).lower()
    transient_markers = (
        "503",
        "unavailable",
        "high demand",
        "overloaded",
        "429",
        "resource_exhausted",
        "rate limit",
        "quota",
        "502",
        "504",
        "500",
        "timed out",
        "timeout",
        "connection reset",
        "temporarily unavailable",
    )
    return any(m in msg for m in transient_markers)


def get_chat_llm(model_name: str | None = None, timeout: float | None = None):
    """Return a cached ChatGoogleGenerativeAI instance for the given model and timeout."""
    from langchain_google_genai import ChatGoogleGenerativeAI

    model = (model_name or config.GEMINI_MODEL).strip()
    t_out = float(timeout if timeout is not None else config.GEMINI_TIMEOUT_S)
    key = (model, t_out)
    cached = _LLM_CACHE.get(key)
    if cached is not None:
        return cached
    llm = ChatGoogleGenerativeAI(
        model=model,
        google_api_key=config.GEMINI_API_KEY,
        thinking_config={"thinking_level": "MINIMAL"},
        max_retries=0,
        timeout=t_out,
    )
    _LLM_CACHE[key] = llm
    return llm


def clear_llm_cache() -> None:
    _LLM_CACHE.clear()


async def invoke_with_fallback(
    fn_for_model: Callable[[str], Awaitable[T]],
    *,
    primary_model: str | None = None,
    fallback_model: str | None = None,
    max_retries: int | None = None,
    operation: str = "llm_call",
) -> T:
    """Invoke an async LLM operation with bounded jittered retries and optional secondary model fallback."""
    primary = (primary_model or config.GEMINI_MODEL).strip()
    secondary = (fallback_model if fallback_model is not None else config.GEMINI_FALLBACK_MODEL).strip()
    retries = config.GEMINI_MAX_RETRIES if max_retries is None else max(0, max_retries)

    models_to_try = [primary]
    if secondary and secondary != primary:
        models_to_try.append(secondary)

    last_exc: BaseException | None = None
    t_start = time.perf_counter()

    for m_idx, model_name in enumerate(models_to_try):
        attempts = (retries + 1) if m_idx == 0 else 1
        for attempt in range(1, attempts + 1):
            t_call = time.perf_counter()
            try:
                res = await fn_for_model(model_name)
                elapsed_ms = round((time.perf_counter() - t_call) * 1000, 1)
                log.info(
                    "LLM ok | op=%s | model=%s | attempt=%d | fallback_used=%s | llm_ms=%.1f",
                    operation,
                    model_name,
                    attempt,
                    m_idx > 0,
                    elapsed_ms,
                )
                return res
            except Exception as exc:
                last_exc = exc
                elapsed_ms = round((time.perf_counter() - t_call) * 1000, 1)
                if is_permanent_auth_error(exc):
                    log.error(
                        "LLM permanent auth/config error | op=%s | model=%s | llm_ms=%.1f | err=%s",
                        operation,
                        model_name,
                        elapsed_ms,
                        sanitize_log_error(exc),
                    )
                    raise

                transient = is_transient_gemini_error(exc)
                log.warning(
                    "LLM attempt failed | op=%s | model=%s | attempt=%d/%d | transient=%s | llm_ms=%.1f | err=%s",
                    operation,
                    model_name,
                    attempt,
                    attempts,
                    transient,
                    elapsed_ms,
                    sanitize_log_error(exc),
                )
                if not transient:
                    break
                if attempt < attempts:
                    delay = min(1.2, (0.3 * (2 ** (attempt - 1))) + random.uniform(0.05, 0.25))
                    await asyncio.sleep(delay)

    total_ms = round((time.perf_counter() - t_start) * 1000, 1)
    log.warning("LLM exhausted all models | op=%s | total_ms=%.1f", operation, total_ms)
    assert last_exc is not None
    raise last_exc
