"""SQLite store for companies, jobs and the application audit trail (data/jobs.db).

Every status change is a committed transaction plus an `events` row, so a crash or Ctrl+C mid-hunt
loses nothing and a re-run resumes where it stopped.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from .schemas import JobPosting

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    ats TEXT NOT NULL,
    token TEXT NOT NULL,
    name TEXT,
    status TEXT NOT NULL DEFAULT 'active',      -- active | dead
    discovered_via TEXT,
    added_at TEXT NOT NULL,
    last_fetched TEXT,
    job_count INTEGER,
    PRIMARY KEY (ats, token)
);
CREATE TABLE IF NOT EXISTS jobs (
    key TEXT PRIMARY KEY,
    ats TEXT NOT NULL,
    company_token TEXT NOT NULL,
    company_name TEXT NOT NULL,
    job_id TEXT NOT NULL,
    title TEXT NOT NULL,
    location TEXT,
    remote INTEGER NOT NULL DEFAULT 0,
    url TEXT,
    apply_url TEXT,
    description TEXT,
    posted_at TEXT,
    salary TEXT,
    departments TEXT,
    dedupe_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'discovered',
    reason TEXT,
    fit_score INTEGER,
    fit_json TEXT,
    build_dir TEXT,
    first_seen TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    applied_at TEXT,
    closed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS jobs_dedupe ON jobs(dedupe_key);
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_key TEXT NOT NULL,
    company_name TEXT NOT NULL,
    name TEXT NOT NULL,
    title TEXT,
    linkedin_url TEXT,
    email_guesses TEXT,          -- JSON list; always unverified guesses
    domain TEXT,
    kind TEXT,                   -- recruiter | hiring_manager | founder
    source TEXT,
    found_at TEXT NOT NULL,
    UNIQUE(job_key, linkedin_url)
);
CREATE TABLE IF NOT EXISTS outreach (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id INTEGER NOT NULL UNIQUE,
    subject TEXT,
    email_body TEXT,
    linkedin_note TEXT,
    status TEXT NOT NULL DEFAULT 'drafted',   -- drafted | sent | replied | skipped
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS searches (
    query TEXT PRIMARY KEY,
    ran_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS probes (
    ats TEXT NOT NULL,
    token TEXT NOT NULL,
    probed_at TEXT NOT NULL,
    PRIMARY KEY (ats, token)
);
CREATE TABLE IF NOT EXISTS job_requirements (
    job_key TEXT PRIMARY KEY,
    json TEXT NOT NULL,
    extracted_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS startups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    norm TEXT NOT NULL UNIQUE,
    domain TEXT,
    website TEXT,
    round TEXT,
    amount_usd INTEGER,
    announced_at TEXT,
    investors TEXT NOT NULL DEFAULT '[]',
    location TEXT,
    country TEXT,
    sources TEXT NOT NULL DEFAULT '[]',
    building TEXT,
    hiring_roles TEXT NOT NULL DEFAULT '[]',
    tech TEXT NOT NULL DEFAULT '[]',
    hiring_engineers REAL,
    fit_score INTEGER,
    fit_json TEXT,
    track TEXT,
    status TEXT NOT NULL DEFAULT 'new',
    note TEXT,
    first_seen TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS startups_domain ON startups(domain) WHERE domain IS NOT NULL;
CREATE TABLE IF NOT EXISTS startup_people (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    startup_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    title TEXT,
    kind TEXT,
    linkedin_url TEXT,
    x_url TEXT,
    emails TEXT NOT NULL DEFAULT '[]',
    source TEXT,
    found_at TEXT NOT NULL,
    UNIQUE(startup_id, name)
);
CREATE TABLE IF NOT EXISTS startup_outreach (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    person_id INTEGER NOT NULL UNIQUE,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    to_email TEXT,
    gmail_draft_id TEXT,
    status TEXT NOT NULL DEFAULT 'drafted',
    created_at TEXT NOT NULL,
    sent_at TEXT,
    followed_up_at TEXT
);
CREATE TABLE IF NOT EXISTS seen_items (
    source TEXT NOT NULL,
    item_id TEXT NOT NULL,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (source, item_id)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_key TEXT NOT NULL,
    ts TEXT NOT NULL,
    status TEXT NOT NULL,
    note TEXT
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm(s: str) -> str:
    s = s.lower()
    s = re.sub(r"\(.*?\)", " ", s)  # "(Remote)", "(NYC)"
    s = re.sub(r"\b(inc|llc|ltd|corp|co|the)\b", " ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    s = re.sub(r"\b(sr|snr)\b", "senior", s)
    return " ".join(s.split())


def dedupe_key(company: str, title: str) -> str:
    """Same company + same normalized title = one application, even across ATSs or locations."""
    return f"{_norm(company)}|{_norm(title)}"


@dataclass
class JobRow:
    key: str
    ats: str
    company_token: str
    company_name: str
    job_id: str
    title: str
    location: str
    remote: bool
    url: str
    apply_url: str
    description: str
    posted_at: Optional[str]
    salary: Optional[str]
    status: str
    reason: Optional[str]
    fit_score: Optional[int]
    fit_json: Optional[str]
    build_dir: Optional[str]
    applied_at: Optional[str]
    first_seen: str
    track: Optional[str] = None
    priority: int = 0
    match_json: Optional[str] = None

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "JobRow":
        return cls(
            key=r["key"], ats=r["ats"], company_token=r["company_token"], company_name=r["company_name"],
            job_id=r["job_id"], title=r["title"], location=r["location"] or "", remote=bool(r["remote"]),
            url=r["url"] or "", apply_url=r["apply_url"] or "", description=r["description"] or "",
            posted_at=r["posted_at"], salary=r["salary"], status=r["status"], reason=r["reason"],
            fit_score=r["fit_score"], fit_json=r["fit_json"], build_dir=r["build_dir"],
            applied_at=r["applied_at"], first_seen=r["first_seen"],
            track=r["track"] if "track" in r.keys() else None,
            priority=r["priority"] if "priority" in r.keys() else 0,
            match_json=r["match_json"] if "match_json" in r.keys() else None,
        )

    def posting(self) -> JobPosting:
        return JobPosting(
            ats=self.ats, company_token=self.company_token, company_name=self.company_name, job_id=self.job_id,
            title=self.title, location=self.location, remote=self.remote, url=self.url, apply_url=self.apply_url,
            description_text=self.description, posted_at=self.posted_at, salary=self.salary,
        )


@dataclass
class UpsertStats:
    new: int = 0
    updated: int = 0
    duplicates: int = 0


class JobStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self._migrate()
        self.db.commit()

    def _migrate(self) -> None:
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(jobs)")}
        for col, ddl in (("track", "TEXT"), ("priority", "INTEGER NOT NULL DEFAULT 0"), ("match_json", "TEXT"), ("gate_json", "TEXT")):
            if col not in cols:
                self.db.execute(f"ALTER TABLE jobs ADD COLUMN {col} {ddl}")
        ocols = {r["name"] for r in self.db.execute("PRAGMA table_info(outreach)")}
        for col in ("sent_at", "followed_up_at"):
            if col not in ocols:
                self.db.execute(f"ALTER TABLE outreach ADD COLUMN {col} TEXT")
        self.db.execute("CREATE INDEX IF NOT EXISTS jobs_priority ON jobs(priority)")

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> "JobStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self.db:
            yield self.db

    # ------------------------------------------------------------------ companies

    def add_company(self, ats: str, token: str, name: str | None = None, via: str = "manual") -> bool:
        with self.tx() as db:
            cur = db.execute(
                "INSERT OR IGNORE INTO companies(ats, token, name, discovered_via, added_at) VALUES (?,?,?,?,?)",
                (ats, token, name, via, now_iso()),
            )
            return cur.rowcount > 0

    def has_company(self, ats: str, token: str) -> bool:
        return self.db.execute("SELECT 1 FROM companies WHERE ats=? AND token=?", (ats, token)).fetchone() is not None

    def companies(self, status: str = "active") -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM companies WHERE status=? ORDER BY ats, token", (status,)))

    def mark_company(self, ats: str, token: str, *, status: str | None = None, name: str | None = None, job_count: int | None = None) -> None:
        with self.tx() as db:
            db.execute(
                "UPDATE companies SET status=COALESCE(?, status), name=COALESCE(?, name), "
                "job_count=COALESCE(?, job_count), last_fetched=? WHERE ats=? AND token=?",
                (status, name, job_count, now_iso(), ats, token),
            )

    # ------------------------------------------------------------------ jobs

    def upsert_jobs(self, jobs: list[JobPosting]) -> UpsertStats:
        stats = UpsertStats()
        ts = now_iso()
        with self.tx() as db:
            for j in jobs:
                dk = dedupe_key(j.company_name, j.title)
                existing = db.execute("SELECT key FROM jobs WHERE key=?", (j.key,)).fetchone()
                if existing:
                    db.execute(
                        "UPDATE jobs SET title=?, location=?, remote=?, url=?, apply_url=?, description=COALESCE(NULLIF(?, ''), description), "
                        "salary=COALESCE(?, salary), closed=0, updated_at=? WHERE key=?",
                        (j.title, j.location, int(j.remote), j.url, j.apply_url, j.description_text, j.salary, ts, j.key),
                    )
                    stats.updated += 1
                    continue
                if db.execute("SELECT 1 FROM jobs WHERE dedupe_key=?", (dk,)).fetchone():
                    stats.duplicates += 1
                    continue
                db.execute(
                    "INSERT INTO jobs(key, ats, company_token, company_name, job_id, title, location, remote, url, apply_url, "
                    "description, posted_at, salary, departments, dedupe_key, status, first_seen, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'discovered',?,?)",
                    (
                        j.key, j.ats, j.company_token, j.company_name, j.job_id, j.title, j.location, int(j.remote), j.url,
                        j.apply_url, j.description_text, j.posted_at, j.salary, json.dumps(j.departments), dk, ts, ts,
                    ),
                )
                db.execute("INSERT INTO events(job_key, ts, status, note) VALUES (?,?,?,?)", (j.key, ts, "discovered", None))
                stats.new += 1
        return stats

    def mark_closed_missing(self, ats: str, token: str, live_keys: set[str]) -> int:
        """Postings that vanished from a board are closed; never apply to them."""
        rows = self.db.execute("SELECT key FROM jobs WHERE ats=? AND company_token=? AND closed=0", (ats, token)).fetchall()
        gone = [r["key"] for r in rows if r["key"] not in live_keys]
        with self.tx() as db:
            for k in gone:
                db.execute("UPDATE jobs SET closed=1, updated_at=? WHERE key=?", (now_iso(), k))
        return len(gone)

    def set_status(self, key: str, status: str, note: str | None = None, **fields: Any) -> None:
        allowed = {"fit_score", "fit_json", "build_dir", "applied_at", "description", "apply_url", "track", "priority", "match_json"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"cannot set {bad}")
        ts = now_iso()
        cols = ", ".join(f"{k}=?" for k in fields)
        sql = f"UPDATE jobs SET status=?, reason=?, updated_at=?{', ' + cols if cols else ''} WHERE key=?"
        with self.tx() as db:
            db.execute(sql, (status, note, ts, *fields.values(), key))
            db.execute("INSERT INTO events(job_key, ts, status, note) VALUES (?,?,?,?)", (key, ts, status, note))

    def get(self, key: str) -> JobRow | None:
        r = self.db.execute("SELECT * FROM jobs WHERE key=?", (key,)).fetchone()
        return JobRow.from_row(r) if r else None

    def jobs(self, status: str | list[str] | None = None, limit: int | None = None, order: str = "fit") -> list[JobRow]:
        sql = "SELECT * FROM jobs WHERE closed=0"
        args: list[Any] = []
        if status:
            statuses = [status] if isinstance(status, str) else status
            sql += f" AND status IN ({','.join('?' * len(statuses))})"
            args += statuses
        if order == "fit":
            sql += " ORDER BY COALESCE(fit_score, -1) DESC, priority DESC, posted_at DESC"
        elif order == "priority":  # what to score next: early-career-looking, then newest
            sql += " ORDER BY priority DESC, posted_at DESC"
        else:
            sql += " ORDER BY updated_at DESC"
        if limit:
            sql += " LIMIT ?"
            args.append(limit)
        return [JobRow.from_row(r) for r in self.db.execute(sql, args)]

    # ------------------------------------------------------------------ market profile

    def track_sample(self, track: str, limit: int | None, min_fit: int = 35) -> list[JobRow]:
        """Jobs of a track worth learning from. A broad track title rule ('engineer') also catches plumbing and civil
        jobs, so only relevant ones count: fit score >= min_fit, or (not scored yet) a title with the track's own
        distinctive word ('AI' for 'AI engineer'). Most reachable first, then best fit, then newest."""
        import re as _re

        generic = {"engineer", "engineering", "developer", "representative", "manager", "specialist", "associate", "and", "of"}
        core = [w for w in _re.findall(r"[a-z0-9]+", track.lower()) if w not in generic]
        rows = self.db.execute(
            "SELECT * FROM jobs WHERE closed=0 AND track=? AND status NOT IN ('filtered_out') AND length(COALESCE(description,''))>300 "
            "ORDER BY priority DESC, COALESCE(fit_score,-1) DESC, posted_at DESC", (track,))
        out = []
        for r in rows:
            fit = r["fit_score"]
            title = r["title"].lower()
            if (fit is not None and fit >= min_fit) or (fit is None and (not core or any(_re.search(rf"\b{w}\b", title) for w in core))):
                out.append(JobRow.from_row(r))
                if limit and len(out) >= limit:
                    break
        return out

    def requirements(self, keys: list[str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            for r in self.db.execute(f"SELECT job_key, json FROM job_requirements WHERE job_key IN ({','.join('?' * len(chunk))})", chunk):
                out[r["job_key"]] = r["json"]
        return out

    def save_requirements(self, key: str, data: str) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO job_requirements (job_key, json, extracted_at) VALUES (?,?,?)", (key, data, now_iso()))

    def set_gate(self, key: str, data: str) -> None:
        with self.db:
            self.db.execute("UPDATE jobs SET gate_json=? WHERE key=?", (data, key))

    def forget_requirements(self, keys: list[str]) -> int:
        """Drop cached extractions so they are read again (e.g. by a different engine)."""
        n = 0
        with self.db:
            for i in range(0, len(keys), 500):
                chunk = keys[i:i + 500]
                n += self.db.execute(f"DELETE FROM job_requirements WHERE job_key IN ({','.join('?' * len(chunk))})", chunk).rowcount
        return n

    def tracks(self) -> list[tuple[str, int]]:
        return [(r["track"], r["n"]) for r in self.db.execute(
            "SELECT track, COUNT(*) n FROM jobs WHERE closed=0 AND track IS NOT NULL AND track!='' AND status!='filtered_out' "
            "GROUP BY track ORDER BY n DESC")]

    def counts(self) -> dict[str, int]:
        return {r["status"]: r["n"] for r in self.db.execute("SELECT status, COUNT(*) n FROM jobs WHERE closed=0 GROUP BY status")}

    def events(self, key: str) -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM events WHERE job_key=? ORDER BY id", (key,)))

    # ------------------------------------------------------------------ caps

    def submitted_since(self, since: datetime) -> int:
        return self.db.execute(
            "SELECT COUNT(*) FROM jobs WHERE status='submitted' AND applied_at >= ?", (since.strftime("%Y-%m-%dT%H:%M:%SZ"),)
        ).fetchone()[0]

    def submitted_today(self) -> int:
        start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        return self.submitted_since(start)

    def company_applications(self, company_name: str, days: int = 30) -> int:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = self.db.execute("SELECT company_name FROM jobs WHERE status='submitted' AND applied_at >= ?", (since,))
        target = _norm(company_name)
        return sum(1 for r in rows if _norm(r["company_name"]) == target)

    # ------------------------------------------------------------------ discovery searches

    def recent_searches(self, days: int = 7) -> set[str]:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {r["query"] for r in self.db.execute("SELECT query FROM searches WHERE ran_at >= ?", (since,))}

    def log_search(self, query: str) -> None:
        with self.tx() as db:
            db.execute("INSERT INTO searches(query, ran_at) VALUES (?, ?) ON CONFLICT(query) DO UPDATE SET ran_at=excluded.ran_at",
                       (query, now_iso()))

    # ------------------------------------------------------------------ probes

    def probed_set(self) -> set[tuple[str, str]]:
        return {(r["ats"], r["token"]) for r in self.db.execute("SELECT ats, token FROM probes")}

    def record_probes(self, misses: list[tuple[str, str]]) -> None:
        if not misses:
            return
        ts = now_iso()
        with self.tx() as db:
            db.executemany("INSERT OR IGNORE INTO probes(ats, token, probed_at) VALUES (?,?,?)", [(a, t, ts) for a, t in misses])

    # ------------------------------------------------------------------ outreach

    def add_contact(self, job_key: str, company: str, name: str, title: str, linkedin_url: str,
                    email_guesses: list[str], domain: str | None, kind: str, source: str) -> int | None:
        with self.tx() as db:
            cur = db.execute(
                "INSERT OR IGNORE INTO contacts(job_key, company_name, name, title, linkedin_url, email_guesses, domain, kind, source, found_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (job_key, company, name, title, linkedin_url, json.dumps(email_guesses), domain, kind, source, now_iso()),
            )
            return cur.lastrowid if cur.rowcount else None

    def contacts(self, job_key: str | None = None) -> list[sqlite3.Row]:
        if job_key:
            return list(self.db.execute("SELECT * FROM contacts WHERE job_key=? ORDER BY id", (job_key,)))
        return list(self.db.execute("SELECT * FROM contacts ORDER BY id DESC"))

    def save_draft(self, contact_id: int, subject: str, email_body: str, linkedin_note: str) -> None:
        ts = now_iso()
        with self.tx() as db:
            db.execute(
                "INSERT INTO outreach(contact_id, subject, email_body, linkedin_note, created_at, updated_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(contact_id) DO UPDATE SET subject=excluded.subject, email_body=excluded.email_body, "
                "linkedin_note=excluded.linkedin_note, updated_at=excluded.updated_at",
                (contact_id, subject, email_body, linkedin_note, ts, ts),
            )

    def set_match(self, key: str, data: str) -> None:
        with self.tx() as db:
            db.execute("UPDATE jobs SET match_json=? WHERE key=?", (data, key))

    def set_outreach_status(self, outreach_id: int, status: str) -> bool:
        if status not in ("drafted", "sent", "replied", "skipped", "followed_up"):
            raise ValueError(status)
        ts = now_iso()
        extra = ", sent_at=COALESCE(sent_at, ?)" if status == "sent" else ", followed_up_at=?" if status == "followed_up" else ""
        args = (status, ts) + ((ts,) if extra else ()) + (outreach_id,)
        with self.tx() as db:
            return db.execute(f"UPDATE outreach SET status=?, updated_at=?{extra} WHERE id=?", args).rowcount > 0

    def outreach_rows(self) -> list[sqlite3.Row]:
        return list(self.db.execute(
            "SELECT o.*, c.name, c.title AS contact_title, c.linkedin_url, c.email_guesses, c.kind, c.company_name, c.job_key, "
            "j.title AS job_title, j.url AS job_url, j.status AS job_status "
            "FROM outreach o JOIN contacts c ON c.id = o.contact_id LEFT JOIN jobs j ON j.key = c.job_key ORDER BY o.id DESC"
        ))

    def jobs_needing_outreach(self, limit: int, min_fit: int = 0) -> list[JobRow]:
        rows = self.db.execute(
            "SELECT * FROM jobs WHERE status IN ('submitted', 'tailored', 'needs_manual') AND closed=0 "
            "AND COALESCE(fit_score, 0) >= ? "
            "AND key NOT IN (SELECT DISTINCT job_key FROM contacts) ORDER BY (status='submitted') DESC, COALESCE(fit_score,0) DESC LIMIT ?",
            (min_fit, limit),
        )
        return [JobRow.from_row(r) for r in rows]
