"""Thin typed wrapper over pydantic-ai: every call returns a Pydantic model, never prose."""

from __future__ import annotations

import contextlib
import contextvars
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Literal, TypeVar, Union

from pydantic import BaseModel
from pydantic_ai import Agent, ToolOutput
from pydantic_ai.models import Model

from ..config import require_api_key

T = TypeVar("T", bound=BaseModel)
ModelLike = Union[str, Model]


class LLMError(RuntimeError):
    """An LLM call failed (network, auth, or the model could not produce the schema)."""


def _run_sync_anywhere(agent: Agent, prompt: str):
    """`run_sync` fails if this thread already runs an event loop (e.g. inside Playwright's sync API).
    In that case run the call on a short-lived worker thread. Returns the full run result."""
    import asyncio

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return agent.run_sync(prompt)
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: agent.run_sync(prompt)).result()


# ------------------------------------------------------------------ usage log (the cost meter)

_USAGE_LOG: Path | None = None
_USAGE_LOCK = threading.Lock()
_JOB: contextvars.ContextVar[str | None] = contextvars.ContextVar("resumectl_job", default=None)


def set_usage_log(path: Path | None) -> None:
    """Where every model call's token usage is appended (data/usage.jsonl). None = off."""
    global _USAGE_LOG
    _USAGE_LOG = path


@contextlib.contextmanager
def usage_job(key: str | None) -> Iterator[None]:
    """Attribute the model calls made inside this block (on this thread) to one job."""
    tok = _JOB.set(key)
    try:
        yield
    finally:
        _JOB.reset(tok)


def job_tagged(param: str):
    """Decorator: model calls made by this function are attributed to the job in argument `param` (anything with .key)."""
    import functools
    import inspect

    def deco(fn):
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            obj = sig.bind_partial(*args, **kwargs).arguments.get(param)
            with usage_job(getattr(obj, "key", None)):
                return fn(*args, **kwargs)
        return wrapper
    return deco


def _model_name(model: ModelLike) -> str:
    return model if isinstance(model, str) else str(getattr(model, "model_name", None) or type(model).__name__)


def _log_usage(model: ModelLike, purpose: str, result) -> None:
    if _USAGE_LOG is None:
        return
    try:
        u = result.usage
        if not hasattr(u, "input_tokens"):  # older pydantic-ai: a method
            u = u()
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "model": _model_name(model), "purpose": purpose,
            "job": _JOB.get(), "input": u.input_tokens or 0, "output": u.output_tokens or 0,
            "cache_read": u.cache_read_tokens or 0, "cache_write": u.cache_write_tokens or 0, "requests": u.requests or 1,
        }
        _USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with _USAGE_LOCK, open(_USAGE_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
    except Exception:  # the meter must never break a run
        pass


def log_raw_usage(model: str, purpose: str, input_tokens: int, output_tokens: int = 0) -> None:
    """Meter entry for non-pydantic-ai calls (ScaleDown SLMs). Same file, same job attribution."""
    if _USAGE_LOG is None:
        return
    try:
        rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "model": model, "purpose": purpose,
               "job": _JOB.get(), "input": int(input_tokens), "output": int(output_tokens), "cache_read": 0, "cache_write": 0,
               "requests": 1}
        _USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with _USAGE_LOCK, open(_USAGE_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
    except Exception:
        pass


Effort = Literal["low", "medium", "high", "xhigh", "max"]


def _is_anthropic(model: ModelLike) -> bool:
    if isinstance(model, str):
        return model.startswith("anthropic:")
    return type(model).__module__.startswith("pydantic_ai.models.anthropic")


def model_settings(model: ModelLike, effort: Effort | None, cache: bool) -> dict:
    """Cost controls, Anthropic only (other providers / test models get nothing).
    effort: less thinking on simple tasks (output tokens are most of the bill).
    cache: cache the system prompt; repeated calls read it at 10% of the input price.
    Prompts below the model's minimum cacheable length are simply not cached (no extra charge)."""
    if not _is_anthropic(model):
        return {}
    s: dict = {}
    if effort:
        s["anthropic_effort"] = effort
    if cache:
        s["anthropic_cache_instructions"] = True
    return s


def run_structured(
    output_type: type[T],
    instructions: str,
    prompt: str,
    model: ModelLike,
    retries: int = 2,
    effort: Effort | None = None,
    cache: bool = False,
) -> T:
    if isinstance(model, str):
        require_api_key(model)
    # strict=False: Anthropic's strict-schema transform forces dict fields (contact links, skills_inventory)
    # to `{}`, silently dropping data. Pydantic still validates the output fully on our side.
    agent = Agent(
        model=model,
        output_type=ToolOutput(output_type, strict=False),
        instructions=instructions,
        retries=retries,
        model_settings=model_settings(model, effort, cache) or None,
    )
    try:
        result = _run_sync_anywhere(agent, prompt)
        _log_usage(model, output_type.__name__, result)
        return result.output
    except Exception as e:  # surface, never swallow
        if "authentication_error" in str(e) or "AuthenticationError" in type(e).__name__:
            raise LLMError(
                "The API key was rejected (401). Check the key in .env (no quotes or spaces, not expired/revoked), "
                "and make sure no stale ANTHROPIC_API_KEY is exported in your shell, which overrides .env."
            ) from e
        raise LLMError(f"{type(e).__name__}: {e}") from e
