"""Read your Gmail (through Composio) so outreach state matches what really happened:

  bounces   Mail Delivery Subsystem / postmaster notices -> the address is flagged `bounced` on the person and the
            outreach row, and is never drafted to again
  sent      drafts you sent -> status `sent`
  existing  before a new draft is created, Gmail is searched for a draft or sent mail to that address, so nobody
            gets the same email twice
Nothing here sends or deletes mail.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from typing import Callable, Optional

from ..jobs.store import JobStore
from . import db

Log = Callable[[str], None]
BOUNCE_QUERY = ("(from:mailer-daemon OR from:postmaster OR subject:(\"Delivery Status Notification\" OR undeliverable "
                "OR \"Mail delivery failed\" OR \"Address not found\")) newer_than:{days}d")
# "wasn't delivered to a@b.com", "Your message to a@b.com has been blocked", "<a@b.com>: 550 ..."
BOUNCED_TO = re.compile(r"(?:delivered to|message to|recipient|address)\s*:?\s*<?([\w.+'-]+@[\w-]+(?:\.[\w-]+)+)>?", re.I)
EMAIL = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")


@dataclass
class SyncReport:
    bounced: list[str] = field(default_factory=list)
    sent: int = 0


def _messages(query: str, account: str, limit: int = 100) -> list[dict]:
    from ..integrations import composio

    r = composio.execute("GMAIL_FETCH_EMAILS", {"query": query, "max_results": limit, "verbose": False}, account=account)
    return list((r.get("data") or {}).get("messages") or [])


def _text(m: dict) -> str:
    pv = m.get("preview") or {}
    return html.unescape(" ".join(str(x) for x in (pv.get("body"), m.get("messageText"), m.get("subject")) if x))


def bounced_in(m: dict) -> list[str]:
    """Addresses a bounce notice says failed. Falls back to every non-Google address in the notice."""
    t = _text(m)
    found = [a.lower().rstrip(".") for a in BOUNCED_TO.findall(t)]
    if not found:
        found = [a.lower().rstrip(".") for a in EMAIL.findall(t)
                 if not re.search(r"(google|gmail|googlemail|mailer-daemon|postmaster)", a, re.I)]
    return list(dict.fromkeys(found))


def _recipients(m: dict) -> list[str]:
    return [a.lower() for a in EMAIL.findall(str(m.get("to") or ""))]


def sync(store: JobStore, account: Optional[str], days: int = 30, log: Log = lambda m: None) -> SyncReport:
    from ..integrations import composio

    rep = SyncReport()
    if not account or not composio.available():
        return rep
    ours = {o["to_email"].lower() for o in db.outreach_rows(store) if o["to_email"]}
    if not ours:
        return rep
    try:
        bounces = _messages(BOUNCE_QUERY.format(days=days), account)
        sent = _messages(f"in:sent newer_than:{days}d", account, 200)
    except composio.ComposioError as e:
        log(f"gmail sync failed: {str(e)[:150]}")
        return rep
    for m in sent:
        for a in _recipients(m):
            if a in ours:
                rep.sent += db.mark_sent(store, a, m.get("messageTimestamp"))
    for m in bounces:
        for a in bounced_in(m):
            if a in ours and db.mark_bounced(store, a):
                rep.bounced.append(a)
    for a in rep.bounced:
        log(f"bounced: {a} (won't be emailed again)")
    return rep


def already_in_gmail(address: str, account: str) -> bool:
    """A draft or sent mail to this address already exists in Gmail."""
    from ..integrations import composio

    try:
        return bool(_messages(f"to:{address} (in:drafts OR in:sent)", account, 5))
    except composio.ComposioError:
        return True   # can't tell: don't risk a duplicate
