"""ScaleDown SLM client: many narrow calls instead of one big prompt.

Endpoints (https://docs.scaledown.ai/api-reference/), shapes verified live on 2026-12-16:
  extract   POST /v1/chat/completions  model=extract-1, response_format json_schema -> structured_result / entities
  classify  POST /classify             text | chunks[{id,text}] (<=50), labels[{name,rubric}], multi_label, reasoning=false
  decide    POST /v1/scaledown         state + questions {choice | noul | score}
  summarize POST /v1/chat/completions  model=summarize-1

The key comes from SCALEDOWN_API_KEY only (never written anywhere). Errors raise ScaleDownError: callers fall back
to the existing Claude path, never to a guessed value. Every call is logged to the usage meter.
"""

from __future__ import annotations

import json
import os
import random
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

BASE_URL = os.environ.get("SCALEDOWN_BASE_URL", "https://api.scaledown.ai").rstrip("/")
EXTRACT_MODEL = "extract-1"
SUMMARIZE_MODEL = "summarize-1"
CLASSIFY_MODEL = "classify-1"
MAX_CHUNKS = 50
MAX_LABELS = 20
MAX_MULTI_LABELS = 16
TIMEOUT = 90.0
RETRY_STATUS = {429, 500, 502, 503, 504}


class ScaleDownError(RuntimeError):
    """A ScaleDown call failed after retries, or the request was invalid."""


def api_key() -> Optional[str]:
    return os.environ.get("SCALEDOWN_API_KEY") or None


def available() -> bool:
    """True when calls can be made: a fake transport is installed, or a real key is in the environment."""
    return _TRANSPORT_OVERRIDE is not None or bool(api_key())


# ------------------------------------------------------------------ transport (swappable for tests / dry-run)

Transport = Callable[[str, dict], tuple[int, Any]]   # (path, body) -> (status, parsed json or text)
_TRANSPORT_OVERRIDE: Optional[Transport] = None
_SEM = threading.BoundedSemaphore(int(os.environ.get("SCALEDOWN_CONCURRENCY", "6")))


def set_transport(t: Optional[Transport]) -> None:
    """Tests and --dry-run install a fake here; None restores the real HTTP transport."""
    global _TRANSPORT_OVERRIDE
    _TRANSPORT_OVERRIDE = t


def _http(path: str, body: dict) -> tuple[int, Any]:
    import httpx

    key = api_key()
    if not key:
        raise ScaleDownError("SCALEDOWN_API_KEY is not set")
    r = httpx.post(BASE_URL + path, json=body, headers={"x-api-key": key}, timeout=TIMEOUT)
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, r.text


def _post(path: str, body: dict, purpose: str, tries: int = 4) -> Any:
    send = _TRANSPORT_OVERRIDE or _http
    last = ""
    for i in range(tries):
        try:
            with _SEM:
                status, data = send(path, body)
        except ScaleDownError:
            raise
        except Exception as e:  # timeouts / connection resets: transient
            status, data = 0, str(e)
        if status == 200:
            _log(path, body, data, purpose)
            return data
        last = f"HTTP {status}: {str(data)[:300]}"
        if status and status not in RETRY_STATUS:
            break
        time.sleep(min(20.0, 1.5 * 2 ** i) + random.random())
    raise ScaleDownError(f"{path} ({purpose}) failed: {last}")


def _log(path: str, body: dict, data: Any, purpose: str) -> None:
    from . import llm

    tokens = 0
    if isinstance(data, dict):
        tokens = data.get("input_tokens") or (data.get("usage") or {}).get("input_tokens") or (data.get("usage") or {}).get("prompt_tokens") or 0
    if not tokens:  # rough fallback so the meter never shows zero for real work
        tokens = len(json.dumps(body)) // 4
    endpoint = {"/classify": "classify", "/v1/scaledown": "decide"}.get(path, body.get("model", "chat"))
    llm.log_raw_usage(f"scaledown:{endpoint}", purpose, int(tokens), 0)


# ------------------------------------------------------------------ calls


EMPTY_RETRIES = int(os.environ.get("SCALEDOWN_EMPTY_RETRIES", "4"))


def extract(text: str, properties: dict[str, dict], instruction: Optional[str] = None, purpose: str = "sd_extract",
            threshold: float | None = None, top_n: int | None = None, retry_empty: int | None = None) -> dict[str, Any]:
    """json_schema extraction. Returns structured_result merged with entities grouped by type:
    {property: value | [values]}. Array properties come back as lists, scalars as a list of every match.

    Observed 2026-12-16: extract sometimes answers 200 with every field empty in <1s (same input succeeds on a retry,
    taking 2-25s). So an all-empty result on a non-trivial input is retried a few times before it is believed."""
    if not text.strip():
        return {}
    tries = (EMPTY_RETRIES if retry_empty is None else retry_empty) if len(text) > 80 else 0
    for i in range(tries + 1):
        out = _extract_once(text, properties, instruction, purpose, threshold, top_n)
        if any(v for v in out.values()):
            return out
        if i < tries and _TRANSPORT_OVERRIDE is None:
            time.sleep(1.5 + random.random() * 2)
    return out


def _extract_once(text, properties, instruction, purpose, threshold, top_n) -> dict[str, Any]:
    msgs = ([{"role": "system", "content": instruction}] if instruction else []) + [{"role": "user", "content": text}]
    body: dict[str, Any] = {
        "model": EXTRACT_MODEL, "messages": msgs,
        "response_format": {"type": "json_schema", "json_schema": {"name": "result", "schema": {"type": "object", "properties": properties}}},
    }
    if threshold is not None:
        body["threshold"] = threshold
    if top_n is not None:
        body["top_n"] = top_n
    data = _post("/v1/chat/completions", body, purpose)
    content = data["choices"][0]["message"]["content"]
    parsed = json.loads(content) if isinstance(content, str) else content
    out: dict[str, Any] = {}
    for e in parsed.get("entities") or []:
        out.setdefault(e.get("type"), []).append(e.get("text"))
    for k, v in (parsed.get("structured_result") or {}).items():
        if isinstance(v, list):
            seen = out.get(k, [])
            out[k] = seen + [x for x in v if x not in seen]
        elif v not in (None, "") and k not in out:
            out[k] = [v]
    return out


@dataclass
class ClassResult:
    top: str
    scores: dict[str, float] = field(default_factory=dict)

    def score(self, label: str) -> float:
        return float(self.scores.get(label, 0.0))


def _labels(labels: list[dict[str, str]], multi: bool) -> list[dict[str, str]]:
    cap = MAX_MULTI_LABELS if multi else MAX_LABELS
    if not 1 <= len(labels) <= cap:
        raise ScaleDownError(f"classify needs 1..{cap} labels, got {len(labels)}")
    return [{"name": l["name"], "rubric": l["rubric"]} for l in labels]


def classify(text: str, labels: list[dict[str, str]], multi_label: bool = False, purpose: str = "sd_classify") -> ClassResult:
    body = {"text": text, "labels": _labels(labels, multi_label), "reasoning": False}
    if multi_label:
        body["multi_label"] = True
    d = _post("/classify", body, purpose)
    return ClassResult(d.get("top_label", ""), {k: float(v) for k, v in (d.get("scores") or {}).items()})


def classify_many(texts: list[str], labels: list[dict[str, str]], multi_label: bool = False,
                  purpose: str = "sd_classify") -> list[ClassResult]:
    """One label set over many texts: chunks of <=50 per request (profile billed once per request)."""
    out: list[ClassResult] = []
    labs = _labels(labels, multi_label)
    for i in range(0, len(texts), MAX_CHUNKS):
        part = texts[i:i + MAX_CHUNKS]
        body = {"chunks": [{"id": str(j), "text": t} for j, t in enumerate(part)], "labels": labs, "reasoning": False}
        if multi_label:
            body["multi_label"] = True
        d = _post("/classify", body, purpose)
        res = {str(r.get("id")): r for r in d.get("results") or []}
        for j in range(len(part)):
            r = res.get(str(j)) or {}
            out.append(ClassResult(r.get("top_label", ""), {k: float(v) for k, v in (r.get("scores") or {}).items()}))
    return out


def decide(state: str, questions: dict[str, dict], purpose: str = "sd_decide") -> dict[str, dict]:
    """Decisions API: {name: {"type": "noul", "instructions": ...} | {"type": "choice", "criteria": {...}}}.
    Returns answers: noul -> {"noul": p}, choice -> {"choice": k, "probabilities": {...}, "confidence": p}."""
    d = _post("/v1/scaledown", {"model": CLASSIFY_MODEL, "state": state, "questions": questions}, purpose)
    return d.get("answers") or {}


def summarize(text: str, instructions: str, max_tokens: int = 300, purpose: str = "sd_summarize") -> str:
    if not text.strip():
        return ""
    body = {"model": SUMMARIZE_MODEL, "messages": [{"role": "system", "content": instructions}, {"role": "user", "content": text}],
            "max_tokens": max_tokens}
    data = _post("/v1/chat/completions", body, purpose)
    content = data["choices"][0]["message"]["content"]
    parsed = json.loads(content) if isinstance(content, str) else content
    out = (parsed.get("summary") if isinstance(parsed, dict) else str(parsed)) or ""
    if not out.strip() and len(text) > 80 and _TRANSPORT_OVERRIDE is None:
        time.sleep(1.5)
        data = _post("/v1/chat/completions", body, purpose)
        content = data["choices"][0]["message"]["content"]
        parsed = json.loads(content) if isinstance(content, str) else content
        out = (parsed.get("summary") if isinstance(parsed, dict) else str(parsed)) or ""
    return out


def extract_document(b64: str, mime: str, properties: dict[str, dict], instruction: Optional[str] = None,
                     purpose: str = "sd_extract_doc") -> dict[str, Any]:
    msgs = ([{"role": "system", "content": instruction}] if instruction else []) + [{"role": "user", "content": "Read the attached document."}]
    body = {"model": EXTRACT_MODEL, "messages": msgs, "document": b64, "document_mime_type": mime,
            "response_format": {"type": "json_schema", "json_schema": {"name": "result", "schema": {"type": "object", "properties": properties}}}}
    data = _post("/v1/chat/completions", body, purpose)
    content = data["choices"][0]["message"]["content"]
    parsed = json.loads(content) if isinstance(content, str) else content
    out = dict(parsed.get("structured_result") or {})
    for e in parsed.get("entities") or []:
        out.setdefault(e.get("type"), e.get("text"))
    return out


# ------------------------------------------------------------------ batches + toolcall


def batch_classify(texts: list[str], labels: list[dict[str, str]], purpose: str = "sd_batch", wait_s: float = 180.0) -> list[ClassResult]:
    """Backlog classification through /v1/batches (<=50 per batch). Observed 2026-12-16: a 2-item batch took ~45 s to
    complete and the output endpoint can hang, so on any timeout / failure this falls back to realtime classify_many."""
    if _TRANSPORT_OVERRIDE is not None or not texts:
        return classify_many(texts, labels, purpose=purpose)
    import httpx

    labs = _labels(labels, False)
    out: list[ClassResult] = []
    try:
        for i in range(0, len(texts), MAX_CHUNKS):
            part = texts[i:i + MAX_CHUNKS]
            jl = "\n".join(json.dumps({"custom_id": str(j), "method": "POST", "url": "/v1/chat/completions",
                                       "body": {"model": "classify", "text": t, "labels": labs}}) for j, t in enumerate(part))
            h = {"x-api-key": api_key() or "", "Content-Type": "application/jsonl"}
            r = httpx.post(BASE_URL + "/v1/batches", content=jl, headers=h, timeout=60)
            r.raise_for_status()
            bid = r.json()["id"]
            t0 = time.time()
            while True:
                st = httpx.get(f"{BASE_URL}/v1/batches/{bid}", headers=h, timeout=30).json()
                if st.get("status") == "completed":
                    break
                if st.get("status") == "failed" or time.time() - t0 > wait_s:
                    raise ScaleDownError(f"batch {bid} {st.get('status')}")
                time.sleep(3)
            o = httpx.get(f"{BASE_URL}/v1/batches/{bid}/output", headers=h, timeout=60)
            res: dict[str, ClassResult] = {}
            for line in o.text.splitlines():
                row = json.loads(line)
                body = (row.get("response") or {}).get("body") or {}
                content = (body.get("choices") or [{}])[0].get("message", {}).get("content") if "choices" in body else None
                d = json.loads(content) if isinstance(content, str) else body
                res[row["custom_id"]] = ClassResult(d.get("top_label", ""), {k: float(v) for k, v in (d.get("scores") or {}).items()})
            _log("/classify", {"chunks": part}, {"input_tokens": sum(len(t) for t in part) // 4}, purpose)
            out += [res.get(str(j)) or ClassResult("", {}) for j in range(len(part))]
        return out
    except Exception:
        return out + classify_many(texts[len(out):], labels, purpose=purpose)


def toolcall(messages: list[dict], tools: list[dict], purpose: str = "sd_toolcall") -> tuple[str, dict]:
    """One routing decision: (tool name, arguments). Exactly one call; it cannot decline (include a 'done' tool)."""
    body = {"model": "toolcall-1", "messages": messages, "tools": tools, "tool_choice": "required"}
    d = _post("/v1/chat/completions", body, purpose)
    tc = (d["choices"][0]["message"].get("tool_calls") or [None])[0]
    if not tc:
        raise ScaleDownError("toolcall returned no call")
    return tc["function"]["name"], json.loads(tc["function"].get("arguments") or "{}")
