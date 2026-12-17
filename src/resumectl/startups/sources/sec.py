"""SEC EDGAR Form D: the official, free record of private raises (US). Each filing names the company, its address,
the amount sold, the date of first sale and the executives / directors (real names and titles).

The SEC asks automated clients to identify themselves with a contact email in the User-Agent. It is read from
SEC_CONTACT_EMAIL (your shell profile) and sent only to sec.gov; without it this source is skipped.
Fair use: at most 10 requests per second (we stay well under).
"""

from __future__ import annotations

import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from typing import Iterator, Optional

from . import RawItem
from ._http import client, get

SEARCH = "https://efts.sec.gov/LATEST/search-index"
DOC = "https://www.sec.gov/Archives/edgar/data/{cik}/{adsh}/primary_doc.xml"
# industry groups that are not operating startups (funds, real estate, banks...): most Form D noise
NOT_STARTUPS = {"pooled investment fund", "hedge fund", "private equity fund", "venture capital fund", "other investment fund",
                "real estate", "reits and finance", "commercial", "residential", "construction", "commercial banking",
                "investing", "insurance", "oil and gas", "coal mining", "mining", "lodging and conventions", "restaurants",
                "agriculture", "airlines and airports", "electric utilities", "tourism and travel services"}
TECH_HINT = {"other technology", "computers", "telecommunications", "biotechnology", "pharmaceuticals", "other health care",
             "health insurance", "manufacturing", "other", "business services", "retailing", "energy conservation",
             "environmental services", "other energy", "other banking and financial services"}


def contact() -> Optional[str]:
    v = os.environ.get("SEC_CONTACT_EMAIL", "").strip()
    return v or None


def _t(el: Optional[ET.Element], path: str) -> str:
    if el is None:
        return ""
    x = el.find(path)
    return (x.text or "").strip() if x is not None and x.text else ""


def parse_form_d(xml_text: str) -> Optional[dict]:
    """Facts from one primary_doc.xml (namespace-agnostic)."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    for el in root.iter():          # drop namespaces so paths stay simple
        if "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    iss = root.find("primaryIssuer")
    off = root.find("offeringData")
    if iss is None or off is None:
        return None
    addr = iss.find("issuerAddress")
    people = []
    for p in root.iter("relatedPersonInfo"):
        name = " ".join(x for x in (_t(p, "relatedPersonName/firstName"), _t(p, "relatedPersonName/middleName"),
                                    _t(p, "relatedPersonName/lastName")) if x)
        rels = [r.text.strip() for r in p.iter("relationship") if r.text]
        clar = _t(p, "relationshipClarification")
        if name:
            people.append({"name": name.title() if name.isupper() else name, "roles": rels, "title": clar})
    amt = _t(off, "offeringSalesAmounts/totalAmountSold")
    total = _t(off, "offeringSalesAmounts/totalOfferingAmount")
    return {
        "name": _t(iss, "entityName"),
        "city": _t(addr, "city"), "state": _t(addr, "stateOrCountry"), "country": "US" if len(_t(addr, "stateOrCountry")) == 2 else "",
        "phone": _t(iss, "issuerPhoneNumber"),
        "year_of_inc": _t(iss, "yearOfInc/value"),
        "industry": _t(off, "industryGroup/industryGroupType"),
        "is_amendment": _t(off, "typeOfFiling/newOrAmendment/isAmendment").lower() == "true",
        "first_sale": _t(off, "typeOfFiling/dateOfFirstSale/value"),
        "amount_sold": int(float(amt)) if amt.replace(".", "", 1).isdigit() else None,
        "offering_total": int(float(total)) if total.replace(".", "", 1).isdigit() else None,
        "securities": [x.tag for x in (off.find("typesOfSecuritiesOffered") if off.find("typesOfSecuritiesOffered") is not None else [])],
        "people": people,
    }


CORP = re.compile(r"\b(inc|incorporated|corp|corporation|pbc|co)\.?$", re.I)
NOT_STARTUP_NAME = re.compile(r"\b(llc|l\.l\.c|lp|l\.p|llp|plc|fund|trust|holdings?|partners|capital|ventures|realty|"
                              r"properties|apartments|mines?|mining|oil|gas|petroleum|reit|spv|bancorp|bank)\b", re.I)


def keep(f: dict, min_usd: int = 250_000, max_usd: int = 30_000_000, since: Optional[str] = None) -> bool:
    if not f or f["is_amendment"] or not f["name"]:
        return False
    name = f["name"].strip().rstrip(",")
    if NOT_STARTUP_NAME.search(name) or not CORP.search(name):
        return False   # Seed / Series A startups are almost always corporations; LLCs / funds / mines are vehicles
    if f["industry"].lower() in NOT_STARTUPS:
        return False
    amt = f["amount_sold"] or 0
    if not (min_usd <= amt <= max_usd):
        return False
    if since and f["first_sale"] and f["first_sale"] < since:
        return False
    yr = f["year_of_inc"]
    if yr.isdigit() and int(yr) < date.today().year - 8:   # an 8+ year-old company isn't raising a seed
        return False
    return True


def fetch(days: int = 30, min_usd: int = 250_000, max_usd: int = 30_000_000, limit: int = 400) -> Iterator[RawItem]:
    who = contact()
    if not who:
        return
    since = (date.today() - timedelta(days=days)).isoformat()
    with client(f"resumectl job-search tool {who}") as c:
        n = 0
        for start in range(0, 2000, 100):
            r = get(c, SEARCH, {"q": "", "forms": "D", "dateRange": "custom", "startdt": since,
                                "enddt": date.today().isoformat(), "from": start})
            hits = (r.json().get("hits", {}) or {}).get("hits", []) if r else []
            if not hits:
                break
            for h in hits:
                src = h.get("_source", {})
                adsh = (src.get("adsh") or h.get("_id", "").split(":")[0]).replace("-", "")
                ciks = src.get("ciks") or []
                if not adsh or not ciks:
                    continue
                time.sleep(0.15)
                d = get(c, DOC.format(cik=int(ciks[0]), adsh=adsh))
                f = parse_form_d(d.text) if d else None
                if not f or not keep(f, min_usd, max_usd, since):
                    continue
                n += 1
                text = (f"{f['name']} filed a Form D: sold ${f['amount_sold']:,} ({f['industry']}), first sale {f['first_sale']}, "
                        f"{f['city']}, {f['state']}. People: " + "; ".join(f"{p['name']} ({', '.join(p['roles'])}"
                                                                             f"{', ' + p['title'] if p['title'] else ''})" for p in f["people"]))
                yield RawItem(source="sec", item_id=adsh, url=f"https://www.sec.gov/Archives/edgar/data/{int(ciks[0])}/{adsh}/",
                              title=f"{f['name']}: Form D, ${f['amount_sold']:,}", text=text,
                              published_at=src.get("file_date") or f["first_sale"], structured={"form_d": f})
                if n >= limit:
                    return
