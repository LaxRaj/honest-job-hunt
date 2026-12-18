"""`resumectl dashboard`: a private, live view of the job pipeline, served on 127.0.0.1 only.

Reads data/jobs.db on every request (so it updates while `hunt` runs). Files are served only from builds/.
State-changing requests need the X-Resumectl header, which a cross-site page can't send without a CORS
preflight this server never approves, so other websites can't drive it.
"""

from __future__ import annotations

import json
import mimetypes
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

from ..config import Settings
from . import actions, studio
from ..jobs.schemas import Preferences
from ..jobs.store import JobStore, now_iso

READY = ("scored", "tailored")
ORDER = ["discovered", "candidate", "scored", "tailored", "needs_manual", "submitted", "low_fit", "filtered_out", "skipped", "failed"]


def _load_prefs(settings: Settings) -> Preferences:
    from ..storage import load_model_yaml

    return load_model_yaml(settings.preferences_path, Preferences) if settings.preferences_path.exists() else Preferences()


def _outreach_due(store: JobStore) -> int:
    from ..jobs.outreach import outreach_today

    try:
        t = outreach_today(store)
        return len(t["send"]) + len(t["follow"])
    except Exception:
        return 0


def _cost_brief(store: JobStore, settings: Settings) -> dict[str, Any]:
    from ..jobs.costs import summary_for

    try:
        c = summary_for(settings.data_dir, store, days=7)
    except Exception:
        return {}
    return {"today": round(c.today, 3), "week": round(c.total, 3), "per_application": round(c.effective_per_application, 3)
            if c.effective_per_application is not None else None, "applications_week": c.applications, "calls": c.calls}


def ui_version() -> str:
    """Changes whenever the page itself changes, so an open tab knows to reload (new tabs, new features)."""
    import hashlib

    return hashlib.sha1((resources.files("resumectl.dashboard") / "static" / "index.html").read_bytes()).hexdigest()[:10]


def file_links(settings: Settings, build_dir: str | None) -> dict[str, str]:
    """URLs (under /files/) for a job's resume, screenshots and audit, if they exist."""
    if not build_dir:
        return {}
    d = Path(build_dir)
    try:
        rel = d.resolve().relative_to(settings.builds_dir.resolve())
    except (ValueError, OSError):
        return {}
    out = {}
    for key, name in (("resume", "resume.pdf"), ("docx", "resume.docx"), ("cheat_sheet", "interview_cheat_sheet.md"),
                      ("before", "apply/before_submit.png"), ("after", "apply/after_submit.png"),
                      ("audit", "apply/application.json"), ("blocked", "apply/blocked.png"), ("error", "apply/error.png")):
        if (d / name).exists():
            out[key] = "/files/" + quote(f"{rel.as_posix()}/{name}")
    return out


def _blocking_questions(reason: str | None) -> list[str]:
    if not reason or not reason.startswith("unanswered required question"):
        return []
    return [q.strip() for q in reason.split(":", 1)[1].split(";") if q.strip()]


def summary(store: JobStore, settings: Settings) -> dict[str, Any]:
    prefs = _load_prefs(settings)
    counts = store.counts()
    db = store.db
    ready_rows = db.execute(
        f"SELECT company_name, COUNT(*) n FROM jobs WHERE closed=0 AND status IN ({','.join('?' * len(READY))}) GROUP BY company_name", READY
    ).fetchall()
    ready_jobs = sum(r["n"] for r in ready_rows)
    cap_per_company = prefs.max_per_company
    applicable = sum(min(r["n"], cap_per_company) for r in ready_rows)
    applied_companies = db.execute("SELECT COUNT(DISTINCT company_name) FROM jobs WHERE status='submitted'").fetchone()[0]
    pipeline_companies = db.execute(
        "SELECT COUNT(DISTINCT company_name) FROM jobs WHERE closed=0 AND status IN ('candidate','scored','tailored','needs_manual','submitted')"
    ).fetchone()[0]
    today = datetime.now(timezone.utc).date()
    trend = []
    for i in range(13, -1, -1):
        day = today - timedelta(days=i)
        n = db.execute("SELECT COUNT(*) FROM jobs WHERE status='submitted' AND substr(applied_at,1,10)=?", (day.isoformat(),)).fetchone()[0]
        trend.append({"day": day.isoformat(), "n": n})
    blockers: Counter[str] = Counter()
    other_manual: Counter[str] = Counter()
    for r in db.execute("SELECT reason FROM jobs WHERE status='needs_manual' AND closed=0"):
        qs = _blocking_questions(r["reason"])
        if qs:
            blockers.update(qs)
        else:
            other_manual[re.sub(r"\s+", " ", (r["reason"] or "unknown"))[:70]] += 1
    tracks = [{"track": r["track"] or "—", "n": r["n"]} for r in db.execute(
        "SELECT track, COUNT(*) n FROM jobs WHERE closed=0 AND status NOT IN ('filtered_out') GROUP BY track ORDER BY n DESC")]
    outreach = {r["status"]: r["n"] for r in db.execute("SELECT status, COUNT(*) n FROM outreach GROUP BY status")}
    citizenship_blocked = db.execute(
        "SELECT COUNT(*) FROM jobs WHERE reason LIKE 'states no sponsorship%' OR (status='low_fit' AND reason LIKE '%citizen%')").fetchone()[0]
    return {
        "counts": {k: counts.get(k, 0) for k in ORDER},
        "companies_total": len(store.companies()),
        "pipeline_companies": pipeline_companies,
        "applied_companies": applied_companies,
        "ready_jobs": ready_jobs,
        "ready_companies": len(ready_rows),
        "applicable_now": applicable,
        "daily_cap": prefs.daily_cap,
        "days_to_clear": (applicable + prefs.daily_cap - 1) // prefs.daily_cap if prefs.daily_cap else None,
        "submitted_today": store.submitted_today(),
        "submitted_week": store.submitted_since(datetime.now(timezone.utc) - timedelta(days=7)),
        "unscored": counts.get("candidate", 0),
        "trend": trend,
        "blockers": [{"question": q, "jobs": n} for q, n in blockers.most_common(12)],
        "manual_other": [{"reason": q, "jobs": n} for q, n in other_manual.most_common(6)],
        "tracks": tracks,
        "outreach": outreach,
        "citizenship_blocked": citizenship_blocked,
        "min_fit": prefs.min_fit,
        "generated_at": now_iso(),
        "ui": ui_version(),
        "cost": _cost_brief(store, settings),
        "outreach_due": _outreach_due(store),
        "market_tracks": len(list((settings.data_dir / "market").glob("*.yaml"))) - int((settings.data_dir / "market" / "declined.yaml").exists())
        if (settings.data_dir / "market").exists() else 0,
    }


def jobs_list(store: JobStore, settings: Settings, status: str | None, q: str | None, track: str | None, limit: int = 500) -> list[dict]:
    statuses = [s for s in (status or "").split(",") if s] or None
    rows = store.jobs(statuses, limit=None, order="recent" if statuses and set(statuses) <= {"submitted"} else "fit")
    out = []
    ql = (q or "").lower()
    for r in rows:
        if track and (r.track or "") != track:
            continue
        if ql and ql not in f"{r.company_name} {r.title} {r.location}".lower():
            continue
        fit = json.loads(r.fit_json) if r.fit_json else {}
        out.append({
            "key": r.key, "company": r.company_name, "title": r.title, "location": r.location, "remote": r.remote,
            "ats": r.ats, "status": r.status, "reason": r.reason, "fit": r.fit_score, "priority": r.priority,
            "track": r.track, "url": r.url, "apply_url": r.apply_url, "applied_at": r.applied_at, "posted_at": r.posted_at,
            "reasons": fit.get("reasons", []), "risks": fit.get("risks", []), "blocking": _blocking_questions(r.reason),
            "files": file_links(settings, r.build_dir),
            "match": json.loads(r.match_json) if r.match_json else None,
        })
        if len(out) >= limit:
            break
    return out


def companies_list(store: JobStore) -> list[dict]:
    rows = store.db.execute(
        "SELECT c.ats, c.token, COALESCE(c.name, c.token) AS name, c.status, c.job_count, c.discovered_via, "
        "(SELECT COUNT(*) FROM jobs j WHERE j.company_token=c.token AND j.ats=c.ats AND j.status='submitted') AS applied, "
        "(SELECT COUNT(*) FROM jobs j WHERE j.company_token=c.token AND j.ats=c.ats AND j.closed=0 AND j.status IN ('scored','tailored')) AS ready, "
        "(SELECT COUNT(*) FROM jobs j WHERE j.company_token=c.token AND j.ats=c.ats AND j.status='needs_manual') AS manual "
        "FROM companies c ORDER BY applied DESC, ready DESC, c.job_count DESC"
    ).fetchall()
    return [dict(r) for r in rows]


def startups_list(store: JobStore, limit: int = 300) -> list[dict]:
    """Funded startups with their people and email drafts (resumectl startups)."""
    from ..startups import db as sdb

    drafts = {}
    for o in sdb.outreach_rows(store):
        drafts.setdefault(o["startup_id"], []).append(o)
    out = []
    for s in sdb.listing(store, ["enriched", "drafted", "contacted", "replied", "held", "new"], limit=limit):
        s["people"] = sdb.people(store, s["id"])
        s["drafts"] = drafts.get(s["id"], [])
        out.append(s)
    order = {"drafted": 0, "enriched": 1, "contacted": 2, "replied": 3, "held": 4, "new": 5}
    out.sort(key=lambda s: (order.get(s["status"], 9), -(s.get("fit_score") or 0)))
    return out


SD_STAGE = {   # usage-log purpose -> pipeline stage
    "startups: triage": "find", "startups: round": "find", "startups: facts": "find", "startups: people in news": "find",
    "startups: issuer": "find", "startups: site lines": "enrich", "startups: tech": "enrich", "startups: team": "enrich",
    "startups: roles": "enrich", "startups: building": "enrich", "startups: judge": "enrich", "startups: titles": "contacts",
    "startups: works here?": "contacts", "startups: pick brag": "draft", "startups: vet identity": "vet",
    "startups: vet company": "vet", "startups: vet building": "vet", "startups: vet roles": "vet",
    "startups: vet contact": "vet", "startups: vet email": "vet",
}
HELD_KINDS = [("wrong company", r"different company|isn't about this company"), ("not early-stage", r"early-stage|Series B|registered with the SEC|above your max"),
              ("not US", r"not US"), ("role unknown", r"role|another employer|may not work"),
              ("email claim unsupported", r"isn't supported|doesn't read cleanly")]


def pipeline_stats(store: JobStore, settings: Settings) -> dict[str, Any]:
    """Live numbers for the Startups pipeline view: every stage, what ScaleDown did there, and what happened to the emails."""
    from ..startups import db as sdb
    from ..startups.email import CONTACT_KINDS, confirmed

    q = store.db.execute
    items = {r[0]: r[1] for r in q("SELECT source, COUNT(*) FROM seen_items GROUP BY source")}
    status = {r[0]: r[1] for r in q("SELECT status, COUNT(*) FROM startups GROUP BY status")}
    by_source: dict[str, int] = {}
    for (src,) in q("SELECT sources FROM startups"):
        for k in {x.get("kind") for x in json.loads(src or "[]")}:
            if k:
                by_source[k] = by_source.get(k, 0) + 1
    kinds: dict[str, int] = {}
    with_email = contactable = 0
    people = [dict(r) for r in q("SELECT kind, emails FROM startup_people")]
    for p in people:
        kinds[p["kind"] or "other"] = kinds.get(p["kind"] or "other", 0) + 1
        ems = json.loads(p["emails"] or "[]")
        ok = any(confirmed(e) for e in ems)
        with_email += int(ok)
        contactable += int(ok and p["kind"] in CONTACT_KINDS)
    outcome: dict[str, dict[str, int]] = {}     # how the address was found -> sent outcome
    out_status: dict[str, int] = {}
    for o in sdb.outreach_rows(store):
        out_status[o["status"]] = out_status.get(o["status"], 0) + 1
        if o["status"] not in ("sent", "bounced", "replied"):
            continue
        r = q("SELECT emails FROM startup_people WHERE id=?", (o["person_id"],)).fetchone()
        e = next((e for e in json.loads(r[0] or "[]") if e["address"].lower() == (o["to_email"] or "").lower()), {})
        how = e.get("how") or ""
        group = ("verified (Icypeas)" if how.startswith("icypeas") else "found on their site" if how.startswith("found on site")
                 else "company pattern" if how.startswith("company pattern") else "guessed")
        res = "bounced" if o["status"] == "bounced" else "replied" if o["status"] == "replied" else "delivered"
        outcome.setdefault(group, {"delivered": 0, "bounced": 0, "replied": 0})[res] += 1
    calls: dict[str, dict[str, Any]] = {}
    try:
        from ..jobs.costs import load_usage

        for e in load_usage(settings.data_dir / "usage.jsonl"):
            pur = e.get("purpose") or ""
            if pur.startswith("startups") and (e.get("model") or "").startswith("scaledown"):
                c = calls.setdefault(pur.split(":", 1)[-1].strip(), {"calls": 0, "tokens": 0, "stage": SD_STAGE.get(pur, "other")})
                c["calls"] += e.get("requests", 1)
                c["tokens"] += e.get("input", 0)
    except Exception:
        pass
    held_why: dict[str, int] = {}
    for (note,) in q("SELECT note FROM startups WHERE status='held'"):
        for name, rx in HELD_KINDS:
            if re.search(rx, note or "", re.I):
                held_why[name] = held_why.get(name, 0) + 1
    sent = sum(out_status.get(k, 0) for k in ("sent", "bounced", "replied"))
    total = sum(status.values())
    return {
        "items": items, "items_total": sum(items.values()), "companies": total, "status": status,
        "enriched": total - status.get("new", 0) - status.get("skipped", 0) - status.get("do_not_contact", 0),
        "held": status.get("held", 0), "held_why": held_why, "vetted": total - status.get("new", 0) - status.get("skipped", 0),
        "by_source": by_source, "people": len(people), "kinds": kinds, "with_email": with_email, "contactable": contactable,
        "drafts": sum(out_status.values()), "out_status": out_status, "sent": sent,
        "bounced": out_status.get("bounced", 0), "replied": out_status.get("replied", 0), "outcome": outcome,
        "calls": calls, "sd_calls": sum(c["calls"] for c in calls.values()),
        "sd_usd": round(sum(c["tokens"] for c in calls.values()) * 0.05 / 1e6, 4),
    }


def outreach_list(store: JobStore) -> list[dict]:
    out = []
    for r in store.outreach_rows():
        d = dict(r)
        d["email_guesses"] = json.loads(d.get("email_guesses") or "[]")
        out.append(d)
    return out


def set_job_status(store: JobStore, key: str, action: str) -> str:
    row = store.get(key)
    if not row:
        raise KeyError(key)
    if action == "submitted":
        store.set_status(key, "submitted", "marked submitted in dashboard", applied_at=now_iso())
    elif action == "skipped":
        store.set_status(key, "skipped", "skipped in dashboard")
    elif action == "retry":
        store.set_status(key, "tailored" if row.build_dir else "scored", "re-queued in dashboard")
    else:
        raise ValueError(action)
    return store.get(key).status


def market_list(settings: Settings) -> list[dict]:
    from ..jobs.market import all_markets, track_slug

    return [{"track": m.track, "slug": track_slug(m.track), "jobs_analyzed": m.jobs_analyzed, "near_full_matches": m.near_full_matches,
             "generated_at": m.generated_at} for m in all_markets(settings.data_dir)]


def market_one(settings: Settings, slug: str) -> dict | None:
    from ..jobs.market import load_market, market_build_dir

    if not re.fullmatch(r"[a-z0-9-]+", slug or ""):
        return None
    mp = load_market(settings.data_dir, slug)
    if not mp:
        return None
    out = mp.model_dump()
    out["files"] = file_links(settings, str(market_build_dir(settings.builds_dir, mp.track)))
    return out


class _Handler(BaseHTTPRequestHandler):
    settings: Settings
    server_version = "resumectl-dashboard"

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data: Any, code: int = 200) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False).encode())

    def do_GET(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        qs = {k: v[0] for k, v in parse_qs(url.query).items()}
        path = url.path
        try:
            if path in ("/", "/index.html"):
                html = (resources.files("resumectl.dashboard") / "static" / "index.html").read_bytes()
                return self._send(200, html, "text/html; charset=utf-8")
            if path.startswith("/files/"):
                return self._file(unquote(path[len("/files/"):]))
            if path.startswith("/api/studio"):
                return self._studio_get(path, qs)
            if path == "/api/market":
                return self._json(market_list(self.settings))
            if path.startswith("/api/market/"):
                data = market_one(self.settings, unquote(path[len("/api/market/"):]))
                return self._json(data) if data else self._json({"error": "not found"}, 404)
            with JobStore(self.settings.jobs_db) as st:
                if path == "/api/summary":
                    return self._json(summary(st, self.settings))
                if path == "/api/jobs":
                    return self._json(jobs_list(st, self.settings, qs.get("status"), qs.get("q"), qs.get("track"),
                                                int(qs.get("limit", "500"))))
                if path == "/api/companies":
                    return self._json(companies_list(st))
                if path == "/api/outreach":
                    return self._json(outreach_list(st))
                if path == "/api/costs":
                    from ..jobs.costs import dashboard_costs

                    return self._json(dashboard_costs(self.settings.data_dir, st))
                if path == "/api/startups/pipeline":
                    return self._json(pipeline_stats(st, self.settings))
                if path == "/api/startups":
                    return self._json(startups_list(st, int(qs.get("limit", "300"))))
                if path == "/api/outreach/today":
                    from ..jobs.outreach import outreach_today

                    return self._json(outreach_today(st))
                if path == "/api/questions":
                    return self._json(actions.question_list(st, self.settings))
                if path == "/api/contradictions":
                    return self._json(actions.contradictions(self.settings))
            self._json({"error": "not found"}, 404)
        except Exception as e:  # pragma: no cover - surfaced to the page
            self._json({"error": f"{type(e).__name__}: {e}"}, 500)

    def do_POST(self) -> None:  # noqa: N802
        if self.headers.get("X-Resumectl") != "1":
            return self._json({"error": "missing X-Resumectl header"}, 403)
        length = int(self.headers.get("Content-Length") or 0)
        url = urlparse(self.path)
        if url.path == "/api/files/references":
            if length > actions.MAX_UPLOAD:
                return self._json({"error": "file is over 10 MB"}, 400)
            name = parse_qs(url.query).get("name", [""])[0]
            try:
                with JobStore(self.settings.jobs_db) as st:
                    return self._json(actions.save_references(st, self.settings, name, self.rfile.read(length)))
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._json({"error": "bad json"}, 400)
        path = urlparse(self.path).path
        if path.startswith("/api/studio/"):
            return self._studio_post(path, body)
        try:
            with JobStore(self.settings.jobs_db) as st:
                m = re.fullmatch(r"/api/jobs/(.+)/status", path)
                if m:
                    return self._json({"status": set_job_status(st, unquote(m.group(1)), body.get("status", ""))})
                if path == "/api/questions/answer":
                    return self._json(actions.answer_question(st, self.settings, body.get("id", ""), body.get("answer", ""),
                                                              body.get("pattern")))
                if path == "/api/rules":
                    return self._json(actions.save_rule(st, self.settings, body.get("values") or {}))
                if path == "/api/questions/skip":
                    return self._json(actions.skip_question(st, self.settings, body.get("id", "")))
                m = re.fullmatch(r"/api/jobs/(.+)/open", path)
                if m:
                    key = unquote(m.group(1))
                    if not st.get(key):
                        raise KeyError(key)
                    actions.open_prefilled(self.settings, key)
                    return self._json({"ok": True})
                m = re.fullmatch(r"/api/outreach/(\d+)/status", path)
                if m:
                    ok = st.set_outreach_status(int(m.group(1)), body.get("status", ""))
                    return self._json({"ok": ok}, 200 if ok else 404)
                m = re.fullmatch(r"/api/startups/(\d+)/status", path)
                if m:
                    from ..startups import db as sdb

                    status = body.get("status", "")
                    if status not in ("skipped", "do_not_contact", "contacted", "replied", "enriched"):
                        raise ValueError("bad status")
                    sdb.update(st, int(m.group(1)), status=status)
                    return self._json({"ok": True})
                m = re.fullmatch(r"/api/startups/outreach/(\d+)/status", path)
                if m:
                    from ..startups import db as sdb

                    ok = sdb.set_outreach_status(st, int(m.group(1)), body.get("status", ""))
                    return self._json({"ok": ok}, 200 if ok else 404)
            self._json({"error": "not found"}, 404)
        except (KeyError, ValueError) as e:
            self._json({"error": str(e)}, 400)

    def _studio_get(self, path: str, qs: dict[str, str]) -> None:
        try:
            if path == "/api/studio":
                return self._json({"builds": studio.list_builds(self.settings), **studio.defaults(self.settings)})
            if path == "/api/studio/estimate":
                return self._json(studio.estimate(self.settings, qs.get("model", "sonnet")))
            if path == "/api/studio/build":
                return self._json(studio.load_build(self.settings, qs.get("dir", "")))
            m = re.fullmatch(r"/api/studio/job/([a-f0-9]+)", path)
            if m and m.group(1) in studio.JOBS:
                return self._json(studio.JOBS[m.group(1)].public())
        except KeyError:
            pass
        self._json({"error": "not found"}, 404)

    def _studio_post(self, path: str, body: dict[str, Any]) -> None:
        from ..config import ConfigError
        from ..validator import ValidationFailed

        s, d, p = self.settings, str(body.get("dir", "")), str(body.get("path", ""))
        try:
            if path == "/api/studio/start":
                return self._json(studio.start_build(s, body).public())
            if path == "/api/studio/bullet":
                return self._json(studio.edit_bullet(s, d, p, str(body.get("text", ""))))
            if path == "/api/studio/delete":
                return self._json(studio.delete_bullet(s, d, p))
            m = re.fullmatch(r"/api/studio/job/([a-f0-9]+)/(reply|continue)", path)
            if m and m.group(2) == "reply":
                return self._json(studio.interview_reply(s, m.group(1), str(body.get("message", ""))))
            if m:
                ents = body.get("entries") or []
                if not isinstance(ents, list) or not all(isinstance(e, dict) for e in ents):
                    raise ValueError("bad entries")
                return self._json(studio.continue_build(s, m.group(1), ents))
            if path == "/api/studio/regenerate":
                return self._json(studio.regenerate_bullet(s, d, p, str(body.get("direction", "")), body.get("hype")))
            if path == "/api/studio/ask":
                return self._json(studio.ask_edit(s, d, str(body.get("message", ""))))
            if path == "/api/studio/layout":
                return self._json(studio.set_layout(s, d, str(body.get("layout", ""))))
            if path == "/api/studio/skill":
                return self._json(studio.skill_action(s, d, str(body.get("skill", "")), str(body.get("action", "")),
                                                      str(body.get("category", ""))))
            if path == "/api/studio/fill":
                return self._json(studio.refill(s, d))
        except KeyError:
            return self._json({"error": "no such build"}, 404)
        except ValidationFailed as e:
            return self._json({"error": "rewrite kept failing checks: " + "; ".join(i.message for i in e.issues[:3])}, 400)
        except (ValueError, ConfigError) as e:
            return self._json({"error": str(e)}, 400)
        except Exception as e:  # pragma: no cover - surfaced to the page
            return self._json({"error": f"{type(e).__name__}: {e}"}, 500)
        self._json({"error": "not found"}, 404)

    def _file(self, rel: str) -> None:
        root = self.settings.builds_dir.resolve()
        target = (root / rel).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return self._json({"error": "not found"}, 404)
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if target.suffix == ".md":
            ctype = "text/plain; charset=utf-8"
        self._send(200, target.read_bytes(), ctype)


def make_server(settings: Settings, port: int = 8765) -> ThreadingHTTPServer:
    handler = type("Handler", (_Handler,), {"settings": settings})
    return ThreadingHTTPServer(("127.0.0.1", port), handler)
