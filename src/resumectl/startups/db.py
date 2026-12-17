"""Storage for startups, their people and email drafts (tables live in jobs/store.py SCHEMA)."""

from __future__ import annotations

import json
import re
from typing import Any, Optional

from ..jobs.store import JobStore, _norm, now_iso

LIST_FIELDS = ("investors", "sources", "hiring_roles", "tech")
SCALAR_FIELDS = ("website", "round", "amount_usd", "announced_at", "location", "country", "building",
                 "hiring_engineers", "fit_score", "fit_json", "track", "status", "note")


def norm_name(name: str) -> str:
    n = _norm(name or "")
    n = re.sub(r"\b(technologies|technology|labs|hq|ai)\b$", "", n).strip()
    return n or _norm(name or "")


def domain_of(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    m = re.match(r"^(?:https?://)?(?:www\.)?([^/:?#]+)", url.strip().lower())
    d = m.group(1) if m else None
    return d if d and "." in d else None


def _row(r) -> dict[str, Any]:
    d = dict(r)
    for k in LIST_FIELDS:
        d[k] = json.loads(d.get(k) or "[]")
    return d


def seen(store: JobStore, source: str, ids: list[str]) -> set[str]:
    out: set[str] = set()
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        q = f"SELECT item_id FROM seen_items WHERE source=? AND item_id IN ({','.join('?' * len(chunk))})"
        out |= {r[0] for r in store.db.execute(q, [source, *chunk])}
    return out


def mark_seen(store: JobStore, source: str, ids: list[str]) -> None:
    with store.db:
        store.db.executemany("INSERT OR IGNORE INTO seen_items (source, item_id, seen_at) VALUES (?,?,?)",
                             [(source, i, now_iso()) for i in ids])


def find(store: JobStore, name: str = "", domain: Optional[str] = None) -> Optional[dict]:
    r = None
    if domain:
        r = store.db.execute("SELECT * FROM startups WHERE domain=?", (domain,)).fetchone()
    if r is None and name:
        r = store.db.execute("SELECT * FROM startups WHERE norm=?", (norm_name(name),)).fetchone()
    return _row(r) if r else None


def upsert(store: JobStore, s: dict[str, Any]) -> int:
    """Insert or merge one company. Lists accumulate; a field already set is kept unless the new value is newer
    funding (a later round date replaces round / amount / date)."""
    domain = s.get("domain") or domain_of(s.get("website"))
    old = find(store, s.get("name", ""), domain)
    now = now_iso()
    if old is None:
        cols = {"name": s["name"], "norm": norm_name(s["name"]), "domain": domain, "first_seen": now, "updated_at": now}
        for k in SCALAR_FIELDS:
            if s.get(k) is not None:
                cols[k] = s[k]
        for k in LIST_FIELDS:
            cols[k] = json.dumps(s.get(k) or [], ensure_ascii=False)
        with store.db:
            cur = store.db.execute(f"INSERT INTO startups ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                                   list(cols.values()))
        return int(cur.lastrowid)
    upd: dict[str, Any] = {}
    newer = bool(s.get("announced_at") and (not old.get("announced_at") or s["announced_at"] > old["announced_at"]))
    for k in SCALAR_FIELDS:
        v = s.get(k)
        if v is None or k == "status":
            continue
        if old.get(k) in (None, "") or (newer and k in ("round", "amount_usd", "announced_at")):
            upd[k] = v
    for k in LIST_FIELDS:
        merged = list(old[k])
        for v in s.get(k) or []:
            if v not in merged:
                merged.append(v)
        if merged != old[k]:
            upd[k] = json.dumps(merged, ensure_ascii=False)
    if domain and not old.get("domain"):
        clash = store.db.execute("SELECT id FROM startups WHERE domain=?", (domain,)).fetchone()
        if not clash:
            upd["domain"] = domain
    if upd:
        upd["updated_at"] = now
        with store.db:
            store.db.execute(f"UPDATE startups SET {', '.join(f'{k}=?' for k in upd)} WHERE id=?", [*upd.values(), old["id"]])
    return int(old["id"])


def update(store: JobStore, sid: int, **fields: Any) -> None:
    if not fields:
        return
    for k in LIST_FIELDS:
        if k in fields and not isinstance(fields[k], str):
            fields[k] = json.dumps(fields[k], ensure_ascii=False)
    fields["updated_at"] = now_iso()
    with store.db:
        store.db.execute(f"UPDATE startups SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?", [*fields.values(), sid])


def get(store: JobStore, sid: int) -> Optional[dict]:
    r = store.db.execute("SELECT * FROM startups WHERE id=?", (sid,)).fetchone()
    return _row(r) if r else None


def listing(store: JobStore, status: Optional[list[str]] = None, limit: Optional[int] = None) -> list[dict]:
    q = "SELECT * FROM startups"
    args: list[Any] = []
    if status:
        q += f" WHERE status IN ({','.join('?' * len(status))})"
        args += status
    q += " ORDER BY COALESCE(announced_at, first_seen) DESC, id DESC"
    if limit:
        q += f" LIMIT {int(limit)}"
    return [_row(r) for r in store.db.execute(q, args)]


def search_name(store: JobStore, text: str) -> list[dict]:
    return [_row(r) for r in store.db.execute("SELECT * FROM startups WHERE name LIKE ? OR domain LIKE ? ORDER BY id DESC",
                                              (f"%{text}%", f"%{text}%"))]


# ------------------------------------------------------------------ people


def add_person(store: JobStore, startup_id: int, name: str, title: str = "", kind: str = "other",
               linkedin_url: Optional[str] = None, x_url: Optional[str] = None, emails: Optional[list[dict]] = None,
               source: str = "") -> Optional[int]:
    name = re.sub(r"\s+", " ", (name or "").strip())
    if len(name.split()) < 2 or len(name) > 60:
        return None
    r = store.db.execute("SELECT * FROM startup_people WHERE startup_id=? AND name=?", (startup_id, name)).fetchone()
    if r is None:
        with store.db:
            cur = store.db.execute(
                "INSERT INTO startup_people (startup_id, name, title, kind, linkedin_url, x_url, emails, source, found_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)", (startup_id, name, title or "", kind, linkedin_url, x_url,
                                               json.dumps(emails or []), source, now_iso()))
        return int(cur.lastrowid)
    upd: dict[str, Any] = {}
    if title and not r["title"]:
        upd["title"] = title
    if linkedin_url and not r["linkedin_url"]:
        upd["linkedin_url"] = linkedin_url
    if x_url and not r["x_url"]:
        upd["x_url"] = x_url
    if kind and kind != "other" and r["kind"] in (None, "", "other"):
        upd["kind"] = kind
    if emails:
        have = json.loads(r["emails"] or "[]")
        addrs = {e["address"] for e in have}
        merged = have + [e for e in emails if e["address"] not in addrs]
        if merged != have:
            upd["emails"] = json.dumps(merged)
    if source and source not in (r["source"] or ""):
        upd["source"] = ((r["source"] or "") + "," + source).strip(",")
    if upd:
        with store.db:
            store.db.execute(f"UPDATE startup_people SET {', '.join(f'{k}=?' for k in upd)} WHERE id=?", [*upd.values(), r["id"]])
    return int(r["id"])


def people(store: JobStore, startup_id: int) -> list[dict]:
    out = []
    for r in store.db.execute("SELECT * FROM startup_people WHERE startup_id=? ORDER BY id", (startup_id,)):
        d = dict(r)
        d["emails"] = json.loads(d["emails"] or "[]")
        out.append(d)
    return out


def set_person(store: JobStore, pid: int, **fields: Any) -> None:
    if "emails" in fields and not isinstance(fields["emails"], str):
        fields["emails"] = json.dumps(fields["emails"])
    with store.db:
        store.db.execute(f"UPDATE startup_people SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?", [*fields.values(), pid])


# ------------------------------------------------------------------ drafts


def save_draft(store: JobStore, person_id: int, subject: str, body: str, to_email: Optional[str],
               gmail_draft_id: Optional[str]) -> int:
    with store.db:
        store.db.execute(
            "INSERT INTO startup_outreach (person_id, subject, body, to_email, gmail_draft_id, status, created_at) "
            "VALUES (?,?,?,?,?, 'drafted', ?) ON CONFLICT(person_id) DO UPDATE SET subject=excluded.subject, "
            "body=excluded.body, to_email=excluded.to_email, gmail_draft_id=excluded.gmail_draft_id",
            (person_id, subject, body, to_email, gmail_draft_id, now_iso()))
    return int(store.db.execute("SELECT id FROM startup_outreach WHERE person_id=?", (person_id,)).fetchone()[0])


def drafted_today(store: JobStore) -> int:
    return int(store.db.execute("SELECT COUNT(*) FROM startup_outreach WHERE substr(created_at,1,10)=?",
                                (now_iso()[:10],)).fetchone()[0])


def outreach_rows(store: JobStore, startup_id: Optional[int] = None) -> list[dict]:
    q = ("SELECT o.*, p.name, p.title, p.kind, p.linkedin_url, p.startup_id, s.name AS company FROM startup_outreach o "
         "JOIN startup_people p ON p.id=o.person_id JOIN startups s ON s.id=p.startup_id")
    args: list[Any] = []
    if startup_id is not None:
        q += " WHERE p.startup_id=?"
        args.append(startup_id)
    return [dict(r) for r in store.db.execute(q + " ORDER BY o.id DESC", args)]


def set_outreach_status(store: JobStore, oid: int, status: str) -> bool:
    if status not in ("drafted", "sent", "replied", "skipped", "followed_up", "bounced"):
        return False
    extra = ", sent_at=?" if status == "sent" else ", followed_up_at=?" if status == "followed_up" else ""
    args = [status] + ([now_iso()] if extra else []) + [oid]
    with store.db:
        n = store.db.execute(f"UPDATE startup_outreach SET status=?{extra} WHERE id=?", args).rowcount
    return n > 0


def used_addresses(store: JobStore) -> set[str]:
    """Every address a draft was ever made for: one email per address, ever."""
    return {r[0].lower() for r in store.db.execute("SELECT to_email FROM startup_outreach WHERE to_email IS NOT NULL")}


def bounced_addresses(store: JobStore) -> set[str]:
    out = set()
    for r in store.db.execute("SELECT emails FROM startup_people"):
        out |= {e["address"].lower() for e in json.loads(r[0] or "[]") if e.get("bounced")}
    return out


def mark_bounced(store: JobStore, address: str) -> int:
    """Flag the address on every person who has it and the outreach rows sent to it. Returns rows changed."""
    address = address.lower()
    n = 0
    for r in store.db.execute("SELECT id, emails FROM startup_people WHERE emails LIKE ?", (f"%{address}%",)).fetchall():
        ems = json.loads(r[1] or "[]")
        for e in ems:
            if e["address"].lower() == address:
                e.update(bounced=True, verified=False)
        set_person(store, r[0], emails=ems)
    with store.db:
        n += store.db.execute("UPDATE startup_outreach SET status='bounced' WHERE lower(to_email)=? AND status!='bounced'",
                              (address,)).rowcount
    return n


def mark_sent(store: JobStore, address: str, when: Optional[str] = None) -> int:
    with store.db:
        return store.db.execute("UPDATE startup_outreach SET status='sent', sent_at=COALESCE(sent_at, ?) "
                                "WHERE lower(to_email)=? AND status='drafted'", (when or now_iso(), address.lower())).rowcount
