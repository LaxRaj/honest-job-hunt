"""Personal emails to funded startups, with no writing model: a fixed template whose every specific comes from a source.

  funding line   the round / amount / investor from the article, filing or YC listing
  building line  ScaleDown's one-sentence summary of the company's OWN site (or its YC one-liner)
  you line       the first sentence of your career narrative + ONE Brag Bank line, verbatim; ScaleDown (classify)
                 picks which entry fits this company best
  hiring line    only when a role was read off their careers page
A slot without a source is dropped, never filled in. Drafts land in your Gmail (Composio); you press send.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from ..agents import scaledown as sd
from ..jobs.store import JobStore
from . import db

ROUND_LABEL = {"pre_seed": "pre-seed round", "seed": "seed round", "series_a": "Series A"}


@dataclass
class Email:
    subject: str
    body: str
    linkedin_note: str
    to: Optional[str]
    brag_id: Optional[str]
    problems: list[str]


def lc_first(t: str) -> str:
    """Lower-case the first letter of an ordinary word only ('Building' -> 'building', 'AI Engineer' stays)."""
    return t[0].lower() + t[1:] if len(t) > 1 and t[0].isupper() and t[1].islower() else t


def possessive(name: str) -> str:
    return f"{name}'" if name.endswith("s") else f"{name}'s"


def _clip(t: str, n: int) -> str:
    t = t.strip().rstrip(".")
    return t if len(t) <= n else t[:n].rsplit(" ", 1)[0]


def _money(n: Optional[int]) -> Optional[str]:
    if not n:
        return None
    if n >= 1_000_000:
        v = n / 1_000_000
        return f"${v:.1f}M".replace(".0M", "M")
    return f"${round(n / 1000)}K"


def funding_line(s: dict) -> Optional[str]:
    kinds = {src.get("kind") for src in s.get("sources") or []}
    rnd = ROUND_LABEL.get(s.get("round") or "")
    amt = _money(s.get("amount_usd"))
    inv = [i for i in s.get("investors") or [] if i and i != "Y Combinator"]
    if kinds & {"news", "x", "fundable"} and (rnd or amt):
        what = " ".join(x for x in (amt, rnd) if x) or "raise"
        lead = f", led by {inv[0]}" if inv else ""
        return f"Congrats on {possessive(s['name'])} {what}{lead}."
    if "sec" in kinds and amt:
        return f"I saw that {s['name']} recently raised {amt}."
    if "yc" in kinds or "Y Combinator" in (s.get("investors") or []):
        return f"I came across {s['name']} through Y Combinator's company list."
    if "hn" in kinds:
        return f"I saw {s['name']}'s launch on Hacker News."
    return None


def headline(profile) -> str:
    first = re.split(r"(?<=[.!?])\s+", (profile.career_narrative or "").strip())[0]
    return first.rstrip(".")[:160]


def pick_brag(profile, s: dict) -> tuple[Optional[str], Optional[str]]:
    """(brag id, verbatim line). ScaleDown scores up to 20 of your entries against what the company builds."""
    from .vet import brag_ok

    def line(b) -> str:
        """Your entry's own words: what you built (first mechanism) and one result (first metric), nothing added."""
        mech = _clip(b.technical_mechanisms[0], 130) if b.technical_mechanisms else ""
        metric = _clip(b.metrics_and_proxies[0], 70) if b.metrics_and_proxies else ""
        return "; ".join(lc_first(x) for x in (mech, metric) if x) or b.title

    # only entries whose own words read cleanly in an email (not "python", not "AWS: I built a whole ...")
    entries = [b for b in profile.brags if b.entry_type in ("experience", "project") and brag_ok(line(b))][:20]
    if not entries:
        return None, None

    text = f"{s['name']} builds: {s.get('building') or 'unknown'}. Tech: {', '.join(s.get('tech') or [])[:300]}. " \
           f"Hiring: {', '.join(s.get('hiring_roles') or [])[:200]}"
    best = entries[0]
    if len(entries) >= 2:
        labels = [{"name": b.id, "rubric": f"Is this experience relevant to the company: {b.title} at {b.organization}: {line(b)[:160]}?"}
                  for b in entries]
        try:
            r = sd.classify(text, labels, purpose="startups: pick brag")
            best = next((b for b in entries if b.id == r.top), best)
        except sd.ScaleDownError:
            pass
    where = f"at {best.organization} ({best.title})" if best.organization else best.title
    return best.id, f"Most relevant: {where}, {line(best)}"


CONTACT_KINDS = ("cto", "eng_lead", "founder", "recruiter")


def confirmed(e: dict) -> bool:
    """An address we have real evidence for: printed on the company's own site, or verified by Icypeas.
    Guesses and pattern-built addresses bounce often (5 of 7 in the first live run) and hurt your sender reputation."""
    if e.get("bounced"):
        return False
    how = e.get("how") or ""
    return how.startswith("found on site") or (how.startswith("icypeas") and e.get("verified") is True)


def best_email(person: dict, allow_unverified: bool = False) -> Optional[str]:
    order = {"found on site": 0, "icypeas": 1, "company pattern": 2, "guess": 3}
    ems = [e for e in person.get("emails") or [] if confirmed(e) or (allow_unverified and not e.get("bounced"))]
    ems.sort(key=lambda e: next((v for k, v in order.items() if (e.get("how") or "").startswith(k)), 9))
    return ems[0]["address"] if ems else None


def contactable(p: dict, s: dict) -> bool:
    """Only people whose role we know (founder / CTO / eng lead / recruiter) and whose title doesn't name another employer."""
    from .pipeline import works_elsewhere

    return p.get("kind") in CONTACT_KINDS and not works_elsewhere(p.get("title") or "", s["name"])


def compose(s: dict, person: dict, profile, allow_unverified: bool = False) -> Email:
    from ..jobs.outreach import OutreachDraft, _draft_problems

    first = person["name"].split()[0]
    me = profile.contact.name or ""
    brag_id, brag = pick_brag(profile, s)
    parts = [f"Hi {first},", ""]
    para = [x for x in (funding_line(s), f"From what I read: {s['building'].strip().rstrip('.')}." if s.get("building") else None) if x]
    if para:
        parts += [" ".join(para), ""]
    you = f"I'm {me}, {lc_first(headline(profile))}." if headline(profile) else f"I'm {me}."
    parts += [" ".join(x for x in (you, f"{brag}." if brag else None) if x), ""]
    roles = s.get("hiring_roles") or []
    ask = (f"I noticed you're hiring for {roles[0]}. Would you be open to a 15-minute call to see if I could help?" if roles
           else "If you're growing the engineering team, would you be open to a 15-minute call to see if I could help?")
    parts += [ask, ""]
    links = " · ".join(v for k, v in profile.contact.links.items() if k in ("linkedin", "github", "website"))
    parts += ["Thanks,", me] + ([links] if links else []) + ["", "(If this isn't relevant, just reply and I won't follow up.)"]
    body = "\n".join(parts).strip()
    subject = f"{s['name']}: engineer who'd like to help"[:59]
    note = f"Hi {first}, {(funding_line(s) or '').strip()} I'm {me}, {headline(profile)[:90]}. Would love to connect.".replace("  ", " ")[:280]
    probs = _draft_problems(OutreachDraft(subject=subject, email_body=body, linkedin_note=note))
    return Email(subject, body, note, best_email(person, allow_unverified), brag_id, probs)


def create_gmail_draft(e: Email, account: Optional[str]) -> Optional[str]:
    from ..integrations import composio

    if not e.to or not account:
        return None
    r = composio.execute("GMAIL_CREATE_EMAIL_DRAFT", {"recipient_email": e.to, "subject": e.subject, "body": e.body,
                                                      "include_signature": False}, account=account)
    d = r.get("data") or {}
    return d.get("id") or (d.get("response_data") or {}).get("id") or (d.get("draft") or {}).get("id") or "created"


@dataclass
class DraftReport:
    drafted: int = 0
    in_gmail: int = 0
    no_email: int = 0
    skipped_existing: int = 0   # a draft / sent mail to that address was already in Gmail
    bounced: list[str] = None
    held: list[str] = None  # held back by the quality gate

    def __post_init__(self):
        self.held = self.held or []
        self.bounced = self.bounced or []


def draft(store: JobStore, prefs, profile, limit: int = 15, log=lambda m: None) -> DraftReport:
    from ..integrations import composio

    rep = DraftReport()
    account = prefs.gmail_account
    if account and composio.available():
        from .gmail_sync import sync

        rep.bounced = sync(store, account, log=log).bounced    # bounces + sent, before anything new is drafted
    bad = db.bounced_addresses(store)
    used = db.used_addresses(store)
    if account and composio.available():   # drafts saved before Gmail was linked: put them in Gmail now
        for o in db.outreach_rows(store):
            if o["gmail_draft_id"] or o["status"] != "drafted" or not o["to_email"]:
                continue
            from .gmail_sync import already_in_gmail

            if o["to_email"].lower() in bad:
                continue
            if already_in_gmail(o["to_email"], account):   # already there: remember that, never upload again
                with store.db:
                    store.db.execute("UPDATE startup_outreach SET gmail_draft_id='existing' WHERE id=?", (o["id"],))
                rep.skipped_existing += 1
                continue
            try:
                gid = create_gmail_draft(Email(o["subject"], o["body"], "", o["to_email"], None, []), account)
            except composio.ComposioError as err:
                log(f"gmail draft failed for {o['name']}: {str(err)[:150]}")
                continue
            if gid:
                with store.db:
                    store.db.execute("UPDATE startup_outreach SET gmail_draft_id=? WHERE id=?", (gid, o["id"]))
                rep.in_gmail += 1
    room = max(0, min(limit, prefs.daily_drafts - db.drafted_today(store)))
    if not room:
        if db.drafted_today(store) >= prefs.daily_drafts:
            log(f"daily cap reached ({prefs.daily_drafts} drafts today)")
        return rep
    dnc = {d.lower() for d in prefs.do_not_contact}
    rows = [s for s in db.listing(store, ["enriched"]) if s["name"].lower() not in dnc and (s.get("domain") or "") not in dnc]
    rows.sort(key=lambda s: -(s.get("fit_score") or 0))
    if account is None:
        log("No Gmail account set (startups.gmail_account): drafts are saved here only. Link your Gmail with "
            "`composio link gmail`, then set the account id.")
    for s in rows:
        if rep.drafted >= room:
            break
        from .pipeline import person_rank

        loose = prefs.allow_unverified_emails
        ppl = sorted(db.people(store, s["id"]), key=person_rank)
        ppl = [p for p in ppl if contactable(p, s) and best_email(p, loose)][: prefs.emails_per_company]
        if not ppl:
            rep.no_email += 1
            continue
        made = 0
        for p in ppl:
            if store.db.execute("SELECT 1 FROM startup_outreach WHERE person_id=?", (p["id"],)).fetchone():
                continue
            from .vet import vet, vet_email

            v = vet(s, p, prefs)        # the sanitation layer: every fact re-checked against its sources
            if not v.ok:
                rep.held.append(f"{s['name']}/{p['name']}: {'; '.join(v.reasons)}")
                db.update(store, s["id"], status="held", note="; ".join(v.reasons)[:500])
                break
            e = compose(v.s, p, profile, loose)
            if not e.to or e.to.lower() in used or e.to.lower() in bad:
                continue
            probs = e.problems + vet_email(v, e.body)     # local text checks + ScaleDown reads it against the facts
            if probs:
                rep.held.append(f"{s['name']}/{p['name']}: {'; '.join(probs)}")
                continue
            for f in v.fixes:
                log(f"{s['name']}: {f}")
            gid = None
            if account and composio.available():
                from .gmail_sync import already_in_gmail

                if already_in_gmail(e.to, account):
                    rep.skipped_existing += 1
                    log(f"{e.to}: already in your Gmail drafts or sent mail, skipped")
                    continue
                try:
                    gid = create_gmail_draft(e, account)
                except composio.ComposioError as err:
                    log(f"gmail draft failed for {p['name']}: {str(err)[:150]}")
            db.save_draft(store, p["id"], e.subject, e.body, e.to, gid)
            used.add(e.to.lower())
            rep.drafted += 1
            rep.in_gmail += int(bool(gid))
            made += 1
            if rep.drafted >= room:
                break
        if made:
            db.update(store, s["id"], status="drafted")
    return rep


def revet(store: JobStore, prefs, profile, delete: bool = False, redo: bool = False, log=lambda m: None) -> list[dict]:
    """Run the sanitation layer over drafts that haven't been sent.

    blocked   a fact failed (wrong company, not early-stage, not US, unknown role): with delete=True the Gmail draft is
              removed and the company is held with the reason
    outdated  facts are fine but the cleaned email reads differently (round added, non-engineering role dropped, ...):
              with redo=True the Gmail draft is removed so `startups draft` writes the clean version
    Only drafts this tool created are touched; nothing is ever sent."""
    from ..integrations import composio
    from .vet import vet, vet_email

    import json as _json

    from .vet import vet_company

    out = []
    # companies enriched before the sanitation layer existed (or by an older run): company checks now
    for c in db.listing(store, ["enriched"]):
        try:
            done = "vet" in _json.loads(c.get("fit_json") or "{}")
        except ValueError:
            done = False
        if done:
            continue
        vc = vet_company(c, prefs)
        fit = {**(_json.loads(c.get("fit_json") or "{}") if c.get("fit_json") else {}),
               "vet": {k: v for k, v in vc.checks.items() if v is not None}}
        if vc.ok:
            db.update(store, c["id"], fit_json=_json.dumps(fit))
        else:
            db.update(store, c["id"], status="held", note="; ".join(vc.reasons)[:500], fit_json=_json.dumps(fit))
            out.append({"id": None, "company": c["name"], "to": "(no draft yet)", "state": "blocked", "reasons": vc.reasons,
                        "changes": [], "removed": False})
    for o in db.outreach_rows(store):
        if o["status"] != "drafted":
            continue
        s = db.get(store, o["startup_id"])
        p = next(x for x in db.people(store, o["startup_id"]) if x["id"] == o["person_id"])
        v = vet(s, p, prefs)
        changes: list[str] = []
        if v.ok:
            e = compose(v.s, p, profile, prefs.allow_unverified_emails)
            v.reasons += vet_email(v, e.body)
            if e.body.strip() != o["body"].strip():
                changes = v.fixes or ["wording (Brag Bank line)"]
        state = "blocked" if v.reasons else "outdated" if changes else "ok"
        row = {"id": o["id"], "company": s["name"], "to": o["to_email"], "state": state, "reasons": v.reasons,
               "changes": changes, "removed": False}
        if (state == "blocked" and delete) or (state == "outdated" and redo):
            gid = o["gmail_draft_id"]
            if gid and gid not in ("existing", "created"):
                try:
                    composio.execute("GMAIL_DELETE_DRAFT", {"draft_id": gid}, account=prefs.gmail_account)
                except composio.ComposioError as err:
                    log(f"could not delete the Gmail draft to {o['to_email']}: {str(err)[:120]}")
                    out.append(row)
                    continue
            with store.db:   # off the books: a clean version can be drafted again
                store.db.execute("DELETE FROM startup_outreach WHERE id=?", (o["id"],))
            if state == "blocked":
                db.update(store, s["id"], status="held", note="; ".join(v.reasons)[:500])
            else:
                db.update(store, s["id"], status="enriched", note=None)
            row["removed"] = True
        out.append(row)
    return out
