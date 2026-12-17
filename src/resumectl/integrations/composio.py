"""Composio bridge: runs `composio execute SLUG --data <json>` (the CLI the user is logged in to).

- Paid tools are listed in PAID with their price per unit. A paid call needs startups.allow_paid and fits within
  the per-run budget, else it raises ComposioError before spending anything. Spend is logged to the usage meter.
- Tests / --dry-run install a fake runner with set_runner().
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from typing import Any, Callable, Optional

PAID: dict[str, float] = {               # USD per unit (row / record / lookup), from Composio's price list 2026-12
    "TRYFUNDABLE_SEARCH_DEALS": 0.06, "TRYFUNDABLE_GET_DEAL": 0.06, "TRYFUNDABLE_LIST_DEAL_INVESTORS": 0.06,
    "LIMADATA_SEARCH_COMPANY_EMPLOYEES": 0.002, "LIMADATA_ENRICH_PERSON": 0.15, "LIMADATA_FIND_PERSON_PROFILES": 0.04,
    "LIMADATA_VERIFY_EMAIL": 0.006, "LIMADATA_FIND_WORK_EMAIL": 0.05,
}
MIN_CHARGE = {"LIMADATA_SEARCH_COMPANY_EMPLOYEES": 0.02}


class ComposioError(RuntimeError):
    pass


Runner = Callable[[str, dict, Optional[str]], dict]
_RUNNER: Optional[Runner] = None
_BUDGET = {"allow_paid": False, "left": 0.0}
_LOCK = threading.Lock()
_CONNECTED: Optional[dict[str, list[dict]]] = None


def set_runner(r: Optional[Runner]) -> None:
    global _RUNNER, _CONNECTED
    _RUNNER, _CONNECTED = r, None


def set_budget(allow_paid: bool, usd: float) -> None:
    _BUDGET.update(allow_paid=allow_paid, left=float(usd))


def available() -> bool:
    return _RUNNER is not None or shutil.which("composio") is not None


def _cli(slug: str, data: dict, account: Optional[str]) -> dict:
    cmd = ["composio", "execute", slug, "--data", json.dumps(data)]
    if account:
        cmd += ["--account", account]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ComposioError(f"{slug}: {e}") from e
    try:
        out = json.loads(p.stdout)
    except ValueError as e:
        raise ComposioError(f"{slug}: {(p.stderr or p.stdout)[:300]}") from e
    if out.get("storedInFile") and out.get("outputFilePath"):   # large results are written to a file by the CLI
        try:
            with open(out["outputFilePath"], encoding="utf-8") as fh:
                full = json.load(fh)
            out = full if "successful" in full else {**out, "data": full.get("data", full)}
        except (OSError, ValueError) as e:
            raise ComposioError(f"{slug}: could not read {out['outputFilePath']}: {e}") from e
    return out


def connections() -> dict[str, list[dict]]:
    global _CONNECTED
    if _CONNECTED is None:
        if _RUNNER is not None:
            _CONNECTED = {}
        else:
            try:
                p = subprocess.run(["composio", "connections", "list"], capture_output=True, text=True, timeout=60)
                _CONNECTED = json.loads(p.stdout)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                _CONNECTED = {}
    return _CONNECTED


def connected(toolkit: str) -> bool:
    if _RUNNER is not None:
        return True
    return any(a.get("status") == "ACTIVE" for a in connections().get(toolkit, []))


def accounts(toolkit: str) -> list[tuple[str, str]]:
    """(word_id, display name) of the user's connected accounts for a toolkit."""
    return [(a.get("word_id", ""), a.get("display_name") or "") for a in connections().get(toolkit, []) if a.get("status") == "ACTIVE"]


def execute(slug: str, data: dict, account: Optional[str] = None, paid_units: int = 1) -> dict:
    """Run one tool. Returns the CLI's JSON ({successful, data, error}). Raises ComposioError on failure."""
    price = PAID.get(slug)
    cost = 0.0
    if price is not None:
        cost = max(price * max(paid_units, 1), MIN_CHARGE.get(slug, 0.0))
        with _LOCK:
            if not _BUDGET["allow_paid"]:
                raise ComposioError(f"{slug} is paid (${cost:.3f}); set startups.allow_paid: true to use it")
            if cost > _BUDGET["left"]:
                raise ComposioError(f"{slug} would cost ${cost:.3f}, over the remaining budget ${_BUDGET['left']:.3f}")
            _BUDGET["left"] -= cost
    res = (_RUNNER or _cli)(slug, data, account)
    if cost:
        _log_cost(slug, cost)
    if not res.get("successful", False):
        raise ComposioError(f"{slug}: {str(res.get('error'))[:300]}")
    return res


def _log_cost(slug: str, usd: float) -> None:
    """Paid Composio calls are priced per unit, not per token: write the dollars straight into the meter."""
    from ..agents import llm

    if llm._USAGE_LOG is None:
        return
    from datetime import datetime, timezone

    rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "model": f"composio:{slug}", "purpose": "composio",
           "job": llm._JOB.get(), "input": 0, "output": 0, "usd": round(usd, 6), "requests": 1}
    with llm._USAGE_LOCK, open(llm._USAGE_LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
