"""Funded-startup outreach, offline: fake ScaleDown transport, fake Composio runner, recorded payloads."""

import json

import pytest

from resumectl.agents import scaledown as sd
from resumectl.integrations import composio
from resumectl.jobs.schemas import Preferences
from resumectl.jobs.store import JobStore
from resumectl.startups import db
from resumectl.startups.sources import RawItem

FORM_D = """<?xml version="1.0"?>
<edgarSubmission xmlns="http://www.sec.gov/edgar/formd">
  <primaryIssuer><entityName>ACME ROBOTICS INC</entityName>
    <issuerAddress><street1>1 Main St</street1><city>San Francisco</city><stateOrCountry>CA</stateOrCountry></issuerAddress>
    <issuerPhoneNumber>415-555-0100</issuerPhoneNumber><yearOfInc><value>2024</value></yearOfInc></primaryIssuer>
  <relatedPersonsList>
    <relatedPersonInfo><relatedPersonName><firstName>Jane</firstName><lastName>Doe</lastName></relatedPersonName>
      <relatedPersonRelationshipList><relationship>Executive Officer</relationship><relationship>Director</relationship></relatedPersonRelationshipList>
      <relationshipClarification>CEO</relationshipClarification></relatedPersonInfo>
  </relatedPersonsList>
  <offeringData><industryGroup><industryGroupType>Other Technology</industryGroupType></industryGroup>
    <typeOfFiling><newOrAmendment><isAmendment>false</isAmendment></newOrAmendment><dateOfFirstSale><value>2026-12-01</value></dateOfFirstSale></typeOfFiling>
    <typesOfSecuritiesOffered><isEquityType>true</isEquityType></typesOfSecuritiesOffered>
    <offeringSalesAmounts><totalOfferingAmount>5000000</totalOfferingAmount><totalAmountSold>3500000</totalAmountSold></offeringSalesAmounts>
  </offeringData>
</edgarSubmission>"""

RSS = """<rss><channel>
<item><title>Kora Security Raises $20 Million Seed Round for AI Cyber Defense - SecurityWeek</title>
<link>https://news.google.com/a</link><guid>g1</guid><pubDate>Tue, 15 Dec 2026 10:00:00 GMT</pubDate>
<description>Kora Security Raises $20 Million Seed Round</description><source url="x">SecurityWeek</source></item>
<item><title>Apple ships new laptops - Verge</title><link>https://news.google.com/b</link><guid>g2</guid>
<pubDate>Tue, 15 Dec 2026 10:00:00 GMT</pubDate><description>laptops</description><source url="x">Verge</source></item>
</channel></rss>"""


@pytest.fixture
def fakes():
    holder = {}

    def install(route, comp=None):
        sd.set_transport(route)
        composio.set_runner(comp or (lambda slug, data, acct: {"successful": True, "data": {}}))
        holder["ok"] = True

    yield install
    sd.set_transport(None)
    composio.set_runner(None)
    composio.set_budget(False, 0)


def chat(content):
    return 200, {"choices": [{"message": {"content": json.dumps(content)}}], "input_tokens": 50}


def test_form_d_parse_and_filters():
    from resumectl.startups.sources import sec

    f = sec.parse_form_d(FORM_D)
    assert f["name"] == "ACME ROBOTICS INC" and f["amount_sold"] == 3_500_000 and f["first_sale"] == "2026-12-01"
    assert f["people"] == [{"name": "Jane Doe", "roles": ["Executive Officer", "Director"], "title": "CEO"}]
    assert sec.keep(f, since="2026-11-01")
    assert not sec.keep({**f, "industry": "Pooled Investment Fund"})          # funds are not startups
    assert not sec.keep({**f, "is_amendment": True})
    assert not sec.keep({**f, "amount_sold": 90_000_000})


def test_sec_skipped_without_contact(monkeypatch):
    from resumectl.startups.sources import sec

    monkeypatch.delenv("SEC_CONTACT_EMAIL", raising=False)
    assert list(sec.fetch(days=7)) == []


def test_rss_parse_strips_publisher():
    from resumectl.startups.sources.news import parse_rss

    items = parse_rss(RSS, "gnews")
    assert items[0].title == "Kora Security Raises $20 Million Seed Round for AI Cyber Defense"
    assert items[0].published_at == "2026-12-15"


def test_money_round_country_helpers():
    from resumectl.startups.pipeline import _company_from_headline, is_us, parse_usd, round_of

    assert parse_usd("$4.5 million") == 4_500_000 and parse_usd("$525K") == 525_000 and parse_usd("€2 million") is None
    assert round_of("Acme raises $3M pre-seed", None) == "pre_seed" and round_of("Acme closes Series A", None) == "series_a"
    assert is_us("Austin, Texas") is True and is_us("Australian") is False and is_us(None, "raises €2 Million") is False
    assert _company_from_headline("Kora Security Raises $20 Million Seed Round") == "Kora Security"


def test_upsert_merges_by_name_and_domain(tmp_path):
    with JobStore(tmp_path / "j.db") as st:
        a = db.upsert(st, {"name": "Acme AI", "round": "seed", "sources": [{"kind": "news", "url": "u1"}]})
        b = db.upsert(st, {"name": "Acme", "website": "https://www.acme.ai/x", "investors": ["YC"], "sources": [{"kind": "yc", "url": "u2"}]})
        assert a == b                                                  # "Acme AI" and "Acme" are the same company
        s = db.get(st, a)
        assert s["domain"] == "acme.ai" and len(s["sources"]) == 2 and s["investors"] == ["YC"]
        assert db.add_person(st, a, "Cher") is None                    # needs a full name
        pid = db.add_person(st, a, "Jane Doe", "CEO", emails=[{"address": "jane@acme.ai", "how": "guess"}])
        db.add_person(st, a, "Jane Doe", emails=[{"address": "j@acme.ai", "how": "icypeas"}])
        assert [e["address"] for e in db.people(st, a)[0]["emails"]] == ["jane@acme.ai", "j@acme.ai"] and pid


def test_find_triages_and_keeps_only_funding(fakes, tmp_path, monkeypatch):
    from resumectl.startups import pipeline
    from resumectl.startups.sources.news import parse_rss

    items = parse_rss(RSS, "gnews")
    yc_item = RawItem(source="yc", item_id="9", url="https://www.ycombinator.com/companies/maritime", title="Maritime",
                      published_at="2026-09-01", structured={"name": "Maritime", "website": "https://maritime.sh", "round": "seed",
                                                             "investors": ["Y Combinator"], "location": "San Francisco, CA"})
    monkeypatch.setattr(pipeline, "collect", lambda prefs, sources, log: items + [yc_item])

    def route(path, body):
        if path == "/classify":
            res = []
            for c in body["chunks"]:
                top = "funding" if "Raises" in c["text"] else "other"
                if body["labels"][0]["name"] == "pre_seed":
                    top = "seed"
                res.append({"id": c["id"], "top_label": top, "scores": {top: 0.9}})
            return 200, {"results": res}
        props = body["response_format"]["json_schema"]["schema"]["properties"]
        if "company" in props:
            return chat({"entities": [{"type": "company", "text": "Kora Security"}, {"type": "amount", "text": "$20 Million"}],
                         "structured_result": None})
        return chat({"structured_result": {"investors": ["Acme Ventures"], "founders": [{"name": "Ana Lee", "title": "CEO"}]}})

    fakes(route)
    prefs = Preferences().startups.model_copy(update={"days": 3650})
    with JobStore(tmp_path / "j.db") as st:
        rep = pipeline.find(st, prefs)
        names = {s["name"] for s in db.listing(st)}
        kora = db.find(st, "Kora Security")
        again = pipeline.find(st, prefs)                               # everything already seen: nothing re-read
        assert names == {"Kora Security", "Maritime"}
        assert kora["round"] == "seed" and kora["amount_usd"] == 20_000_000 and kora["investors"] == ["Acme Ventures"]
        assert [p["name"] for p in db.people(st, kora["id"])] == ["Ana Lee"]
        assert rep.dropped.get("not a funding / launch / hiring item") == 1 and again.new_items == 0


def test_email_pattern_inference():
    from resumectl.startups.pipeline import apply_pattern, email_pattern

    ppl = [{"name": "Jane Doe"}, {"name": "Raj Patel"}]
    assert email_pattern(["hello@acme.ai", "jane.doe@acme.ai"], ppl, "acme.ai") == "first.last"
    assert apply_pattern("first.last", "Raj Patel", "acme.ai") == "raj.patel@acme.ai"
    assert email_pattern(["hello@acme.ai"], ppl, "acme.ai") is None   # generic inboxes reveal no pattern


def test_compose_uses_only_sourced_facts(fakes, profile):
    from resumectl.startups.email import compose

    fakes(lambda path, body: (200, {"top_label": profile.brags[0].id, "scores": {profile.brags[0].id: 0.9}}))
    s = {"name": "Acme Labs", "round": "seed", "amount_usd": 4_500_000, "investors": ["Acme Ventures"], "building": "Acme builds robots for warehouses.",
         "hiring_roles": [], "tech": ["Python"], "sources": [{"kind": "news"}]}
    e = compose(s, {"name": "Jane Doe", "emails": [{"address": "jane@acme.ai", "how": "icypeas (ultra_sure)", "verified": True}]}, profile)
    assert "Congrats on Acme Labs' $4.5M seed round, led by Acme Ventures." in e.body
    assert "From what I read: Acme builds robots for warehouses." in e.body and e.to == "jane@acme.ai"
    b = profile.brags[0]
    assert b.technical_mechanisms[0].rstrip(".")[:40].lower() in e.body.lower()   # your own words, verbatim
    assert "hiring" not in e.body                                                 # no role found -> no hiring line
    assert not e.problems and "!" not in e.body


def test_draft_one_per_company_and_daily_cap(fakes, tmp_path, profile):
    from resumectl.startups.email import draft

    calls = []

    def comp(slug, data, acct):
        calls.append((slug, data, acct))
        if slug == "GMAIL_FETCH_EMAILS":
            return {"successful": True, "data": {"messages": []}}
        return {"successful": True, "data": {"id": f"r{len(calls)}"}}

    fakes(lambda path, body: (200, {"top_label": "x", "scores": {}}), comp)
    prefs = Preferences().startups.model_copy(update={"gmail_account": "gmail_me", "daily_drafts": 1})
    ok = {"how": "icypeas (ultra_sure)", "verified": True}
    with JobStore(tmp_path / "j.db") as st:
        for n in ("Alpha Co", "Beta Co"):
            sid = db.upsert(st, {"name": n, "round": "seed", "sources": [{"kind": "news"}]})
            db.update(st, sid, status="enriched")
            db.add_person(st, sid, f"Ann {n.split()[0]}", "CTO", "cto", emails=[{"address": f"ann@{n[:4].lower()}.com", **ok}])
            db.add_person(st, sid, f"Bob {n.split()[0]}", "CEO", "founder", emails=[{"address": f"bob@{n[:4].lower()}.com", **ok}])
        rep = draft(st, prefs, profile)
        rows = db.outreach_rows(st)
    made = [c for c in calls if c[0] == "GMAIL_CREATE_EMAIL_DRAFT"]
    assert rep.drafted == 1 and rep.in_gmail == 1                     # daily cap 1
    assert rows[0]["name"].startswith("Ann") and rows[0]["gmail_draft_id"] == f"r{len(calls)}"   # CTO first, one per company
    assert len(made) == 1 and made[0][2] == "gmail_me" and made[0][1]["recipient_email"].startswith("ann@")
    assert not any(c[0].endswith("SEND_EMAIL") or c[0].endswith("SEND_DRAFT") for c in calls)   # never sends


def test_paid_composio_tools_need_opt_in_and_budget(fakes):
    fakes(lambda p, b: (200, {}), lambda slug, data, acct: {"successful": True, "data": {}})
    composio.set_budget(False, 5)
    with pytest.raises(composio.ComposioError):
        composio.execute("LIMADATA_SEARCH_COMPANY_EMPLOYEES", {"company_domains": ["acme.ai"]})
    composio.set_budget(True, 0.01)
    with pytest.raises(composio.ComposioError):                       # $0.02 minimum > $0.01 left
        composio.execute("LIMADATA_SEARCH_COMPANY_EMPLOYEES", {"company_domains": ["acme.ai"]})
    composio.set_budget(True, 1.0)
    assert composio.execute("LIMADATA_SEARCH_COMPANY_EMPLOYEES", {"company_domains": ["acme.ai"]})["successful"]
    assert composio.execute("GMAIL_CREATE_EMAIL_DRAFT", {})["successful"]   # free tools need no budget


def test_only_confirmed_emails_and_known_roles_get_drafts(fakes, tmp_path, profile):
    from resumectl.startups.email import best_email, contactable, draft

    assert best_email({"emails": [{"address": "a@x.com", "how": "guess"}]}) is None
    assert best_email({"emails": [{"address": "a@x.com", "how": "guess"}]}, allow_unverified=True) == "a@x.com"
    assert best_email({"emails": [{"address": "a@x.com", "how": "icypeas (ultra_sure)", "verified": True, "bounced": True}]}, True) is None
    assert best_email({"emails": [{"address": "a@x.com", "how": "found on site"}]}) == "a@x.com"
    s = {"name": "SpaceRelays"}
    assert not contactable({"kind": "founder", "title": "CEO - Skyroot Aerospace"}, s)
    assert not contactable({"kind": "other", "title": ""}, s)
    assert contactable({"kind": "cto", "title": "Founder/CTO"}, s)

    fakes(lambda path, body: (200, {"top_label": "x", "scores": {}}),
          lambda slug, data, acct: {"successful": True, "data": {"messages": []} if slug == "GMAIL_FETCH_EMAILS" else {"id": "d1"}})
    prefs = Preferences().startups.model_copy(update={"gmail_account": "me"})
    with JobStore(tmp_path / "j.db") as st:
        sid = db.upsert(st, {"name": "Guessy", "round": "seed", "sources": [{"kind": "news"}]})
        db.update(st, sid, status="enriched")
        db.add_person(st, sid, "Gus Guess", "CEO", "founder", emails=[{"address": "gus@guessy.ai", "how": "guess"}])
        rep = draft(st, prefs, profile)
    assert rep.drafted == 0 and rep.no_email == 1


def test_works_elsewhere_rule():
    from resumectl.startups.pipeline import works_elsewhere as w

    assert w("real estate agent, Coldwell Banker", "Topmoon") and w("Founding Engineer at Stripe", "Hoid")
    assert not w("CEO, Folio Photonics", "Folio Photonics") and not w("Co-founder @ Hoid", "Hoid") and not w("Head of Software", "FreeFly")


def test_gmail_sync_marks_bounces_and_sent_and_blocks_duplicates(fakes, tmp_path, profile):
    from resumectl.startups.email import draft
    from resumectl.startups.gmail_sync import sync

    created = []

    def comp(slug, data, acct):
        if slug == "GMAIL_FETCH_EMAILS":
            q = data["query"]
            if "mailer-daemon" in q:
                return {"successful": True, "data": {"messages": [{"preview": {"body": "Address not found Your message wasn&#39;t "
                        "delivered to ann@alpha.ai because the address couldn&#39;t be found"}}]}}
            if q.startswith("in:sent"):
                return {"successful": True, "data": {"messages": [{"to": "bob@beta.ai", "messageTimestamp": "2026-12-17T06:00:00Z"}]}}
            if "carl@gamma.ai" in q:     # a draft to Carl is already sitting in Gmail
                return {"successful": True, "data": {"messages": [{"id": "x"}]}}
            return {"successful": True, "data": {"messages": []}}
        created.append(data["recipient_email"])
        return {"successful": True, "data": {"id": "new"}}

    fakes(lambda path, body: (200, {"top_label": "x", "scores": {}}), comp)
    ok = {"how": "icypeas (ultra_sure)", "verified": True}
    prefs = Preferences().startups.model_copy(update={"gmail_account": "me"})
    with JobStore(tmp_path / "j.db") as st:
        ids = {}
        for n, person in (("Alpha", "Ann Alpha"), ("Beta", "Bob Beta"), ("Gamma", "Carl Gamma")):
            sid = db.upsert(st, {"name": n, "round": "seed", "sources": [{"kind": "news"}]})
            db.update(st, sid, status="enriched")
            ids[n] = db.add_person(st, sid, person, "CEO", "founder", emails=[{"address": f"{person.split()[0].lower()}@{n.lower()}.ai", **ok}])
        for n in ("Alpha", "Beta"):
            db.save_draft(st, ids[n], "s", "b", f"{'ann' if n == 'Alpha' else 'bob'}@{n.lower()}.ai", "g")
        rep = sync(st, "me")
        status = {o["to_email"]: o["status"] for o in db.outreach_rows(st)}
        assert rep.bounced == ["ann@alpha.ai"] and status == {"ann@alpha.ai": "bounced", "bob@beta.ai": "sent"}
        assert "ann@alpha.ai" in db.bounced_addresses(st)
        r = draft(st, prefs, profile)
    assert created == [] and r.skipped_existing == 1     # Carl already had a draft in Gmail: no duplicate


def test_pipeline_stats_counts_outcomes_by_email_source(tmp_path):
    from types import SimpleNamespace

    from resumectl.dashboard.server import pipeline_stats

    with JobStore(tmp_path / "j.db") as st:
        sid = db.upsert(st, {"name": "Alpha", "round": "seed", "sources": [{"kind": "yc"}, {"kind": "news"}]})
        a = db.add_person(st, sid, "Ann Alpha", "CEO", "founder", emails=[{"address": "ann@alpha.ai", "how": "guess"}])
        b = db.add_person(st, sid, "Bob Alpha", "CTO", "cto", emails=[{"address": "bob@alpha.ai", "how": "icypeas (ultra_sure)", "verified": True}])
        db.save_draft(st, a, "s", "b", "ann@alpha.ai", "g1")
        db.save_draft(st, b, "s", "b", "bob@alpha.ai", "g2")
        db.mark_bounced(st, "ann@alpha.ai")
        db.mark_sent(st, "bob@alpha.ai")
        d = pipeline_stats(st, SimpleNamespace(data_dir=tmp_path))
    assert d["sent"] == 2 and d["bounced"] == 1 and d["contactable"] == 1
    assert d["outcome"] == {"guessed": {"delivered": 0, "bounced": 1, "replied": 0},
                            "verified (Icypeas)": {"delivered": 1, "bounced": 0, "replied": 0}}
    assert d["by_source"] == {"yc": 1, "news": 1}


def test_dashboard_costs_split_by_provider_and_process(tmp_path):
    from resumectl.jobs.costs import dashboard_costs

    rows = [{"ts": "2026-12-17T01:00:00+00:00", "model": "scaledown:extract", "purpose": "startups: facts", "input": 1_000_000},
            {"ts": "2026-12-16T01:00:00+00:00", "model": "anthropic:claude-haiku-5-5", "purpose": "FitScore", "input": 1000, "output": 100},
            {"ts": "2026-12-17T02:00:00+00:00", "model": "composio:LIMADATA_VERIFY_EMAIL", "purpose": "composio", "usd": 0.006}]
    (tmp_path / "usage.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    with JobStore(tmp_path / "j.db") as st:
        d = dashboard_costs(tmp_path, st)
    assert d["providers"]["ScaleDown"]["usd"] == 0.05 and d["providers"]["Composio"]["usd"] == 0.006
    procs = {p["name"]: p for p in d["processes"]}
    assert set(procs) == {"Startup outreach", "Job applications"} and procs["Startup outreach"]["usd"] == 0.056
    assert d["since"] == "2026-12-16" and d["units"]["drafts"] == 0


def _prefs(**kw):
    return Preferences().startups.model_copy(update=kw)


def test_vet_blocks_wrong_company_non_us_old_filers_and_unknown_roles(fakes):
    from resumectl.startups.vet import vet

    founder = {"name": "Dana Doe", "title": "Co-founder & CTO", "kind": "cto", "linkedin_url": "https://www.linkedin.com/in/dana"}
    # the site describes another business than the news -> held
    fakes(lambda path, body: (200, {"top_label": "different", "scores": {"same": 0.05, "different": 0.95}}))
    s = {"name": "Parachute", "domain": "parachutehealth.com", "round": "seed", "building": "Parachute builds DME ordering for clinicians",
         "sources": [{"kind": "news", "quote": "Legal AI startup Parachute raises $2.98M seed to target smaller firms"}]}
    v = vet(s, founder, _prefs())
    assert not v.ok and "different company" in v.reasons[0]

    fakes(lambda path, body: (200, {"top_label": "same", "scores": {"same": 0.9, "different": 0.1}}))
    india = {**s, "name": "Kello", "building": "Kello builds AI recruiting",
             "sources": [{"kind": "news", "quote": "Kello raises $3.7 mn seed funding led by Peak XV"}]}
    assert "not US" in vet(india, founder, _prefs()).reasons[0]
    br = {**founder, "linkedin_url": "https://br.linkedin.com/in/x"}
    assert "br.linkedin.com" in vet({**india, "sources": [{"kind": "news", "quote": "Jumpad raises $2.6M in seed funding"}]}, br, _prefs()).reasons[0]
    assert vet(india, founder, _prefs(countries=[])).ok          # anywhere allowed -> fine

    onfleet = {"name": "Onfleet, Inc.", "round": "undisclosed", "amount_usd": 6_500_000,
               "sources": [{"kind": "sec", "quote": "Onfleet, Inc.: Form D, $6,500,000",
                            "url": "https://www.sec.gov/Archives/edgar/data/1690616/000169061626000003/"}]}
    r = vet(onfleet, {"name": "Cory Woolf", "title": "Executive Officer", "kind": "founder"}, _prefs()).reasons
    assert any("registered with the SEC years ago" in x for x in r) and any("Executive Officer" in x for x in r)


def sd_judge(yes=0.9, decide=None):
    """A fake ScaleDown that answers each check by its labels: positive (yes) unless told otherwise."""
    good = {"same", "clear", "engineering", "works_here"}

    def route(path, body):
        if path == "/v1/scaledown":
            qs = body["questions"]
            ans = {k: ({"choice": "us", "confidence": 0.9} if q["type"] == "choice" else {"noul": (decide or {}).get(k, yes)})
                   for k, q in qs.items()}
            return 200, {"answers": ans}
        names = [l["name"] for l in body["labels"]]
        top = next((n for n in names if n in good), names[0])
        res = {"top_label": top, "scores": {top: yes}}
        if "chunks" in body:
            return 200, {"results": [{"id": c["id"], **res} for c in body["chunks"]]}
        return 200, res
    return route


def test_vet_cleans_wording_from_sources_only(fakes):
    from resumectl.startups.vet import building_sentence, eng_role, recount_funding, vet

    fakes(sd_judge())
    s = {"name": "Neuralwatt", "round": "undisclosed", "amount_usd": 7_000_000, "investors": ["a16z"],
         "building": "The company builds energy-efficient AI inference",
         "hiring_roles": ["Head of Commercialization", "Member of Technical Staff, Datacenter Systems"],
         "sources": [{"kind": "news", "quote": "Neuralwatt Raises $7-MM Seed Round for Data Center Power Software"},
                     {"kind": "news", "quote": "Neuralwatt Raises $7M Seed to Expand AI Power Software Deployment"},
                     {"kind": "hn", "quote": "Neuralwatt | SF | Senior Engineer | $160K-$200K"}]}
    v = vet(s, {"name": "Scott C", "title": "Co-founder, CTO", "kind": "cto"}, _prefs())
    assert v.ok and v.s["round"] == "seed" and v.s["amount_usd"] == 7_000_000          # HN salary ignored
    assert v.s["investors"] == []                                                       # no source says "led by a16z"
    assert v.s["building"] == "Neuralwatt builds energy-efficient AI inference"
    assert v.s["hiring_roles"] == ["Member of Technical Staff, Datacenter Systems"]
    assert eng_role(["Sales Agent", "Growth Marketer"]) is None
    assert building_sentence({"name": "Multifactor", "building": "Zero-trust auth for AI agents."}) == "Multifactor works on zero-trust auth for AI agents"
    assert building_sentence({"name": "fliptexts", "building": "Flip builds an AI money manager"}) is None
    assert recount_funding({"sources": [{"kind": "news", "quote": "X raises seed round led by Y"}]}) == ("seed", None)


def test_brag_and_text_checks():
    from resumectl.startups.vet import brag_ok, display_name, text_problems

    assert not brag_ok("python; helped 4 members reduce taxes")
    assert not brag_ok("AWS: I built a whole bartar marketplace for on-campus services")
    assert brag_ok("multi-step AI agent with designed tool-use schema, prompt chain; led 12+ pairing sessions")
    assert display_name("Onfleet, Inc.") == "Onfleet"
    assert text_problems("Hi Ann,\n\nCongrats on None's round.") and text_problems("We build build tools.")
    assert not text_problems("Hi Ann,\n\nCongrats on Acme's $4M seed round. From what I read: Acme builds robots.\n\ngithub.com/x · site.pro")


def test_scaledown_checks_hold_bad_companies_and_unsupported_emails(fakes):
    from resumectl.startups.vet import vet, vet_company, vet_email

    s = {"name": "Acme", "round": "seed", "amount_usd": 3_000_000, "building": "Acme builds robots for warehouses",
         "sources": [{"kind": "news", "quote": "Acme raises $3M seed round"}]}
    cto = {"name": "Ann Lee", "title": "CTO", "kind": "cto", "source": "site"}
    fakes(sd_judge(decide={"early": 0.1}))
    assert any("not an early-stage" in r for r in vet_company(s, _prefs()).reasons)
    fakes(sd_judge(decide={"works_here": 0.1}))
    assert any("may not work" in r for r in vet(s, cto, _prefs()).reasons)
    fakes(sd_judge(decide={"funding": 0.2}))
    v = vet(s, cto, _prefs())
    assert v.ok and any("funding" in r for r in vet_email(v, "Hi Ann,\n\nCongrats on Acme's $3M seed round."))
    assert not vet_email(v, "Hi Ann,\n\nThanks for reading.")        # no funding claim made: not asked about it


def test_enrich_holds_company_before_contact_lookup(fakes, tmp_path, monkeypatch):
    from resumectl.startups import pipeline

    calls = []
    fakes(sd_judge(decide={"early": 0.05}), lambda slug, data, acct: calls.append(slug) or {"successful": True, "data": {}})
    monkeypatch.setattr(pipeline, "fetch_site", lambda url, max_chars=40000: {"home": "Acme builds robots for warehouses."})
    with JobStore(tmp_path / "j.db") as st:
        sid = db.upsert(st, {"name": "Acme", "website": "https://acme.ai", "round": "seed",
                             "sources": [{"kind": "news", "quote": "Acme raises $3M seed round"}]})
        r = pipeline.enrich_one(st, db.get(st, sid), _prefs(), "candidate", [], lambda q: [])
        row = db.get(st, sid)
    assert r["held"] and row["status"] == "held" and "early-stage" in row["note"]
    assert not any(c.startswith("ICYPEAS") for c in calls)           # no email lookups spent on a held company


def test_roundup_headlines_and_open_raises(fakes):
    from resumectl.startups.vet import recount_funding, vet_company

    akara = {"name": "Akara", "sources": [{"kind": "news", "quote": "Akara Raises $5.5M | CareLumi Closes Oversubscribed $2.5M Pre-Seed Round"}]}
    assert recount_funding(akara) == (None, 5_500_000)                 # the pre-seed belongs to CareLumi
    fakes(sd_judge())
    night = {"name": "Nightrush", "round": "seed", "amount_usd": 2_000_000, "sources": [{"kind": "news",
             "quote": "Nightrush to Host Dec. 15 Investor Webinar on AI Hospitality Marketplace and $2 Million Seed Round"}]}
    assert any("may not be closed" in r for r in vet_company(night, _prefs()).reasons)
    fakes(sd_judge(decide={"closed": 0.1}))
    done = {"name": "Acme", "round": "seed", "sources": [{"kind": "news", "quote": "Acme announces $3M seed round"}]}
    assert any("already raised" in r for r in vet_company(done, _prefs()).reasons)


def test_round_named_only_when_a_headline_says_it(fakes):
    from resumectl.startups.vet import vet_company

    fakes(sd_judge())
    akara = {"name": "Akara", "round": "pre_seed", "amount_usd": 5_500_000,
             "sources": [{"kind": "news", "quote": "Akara Raises $5.5M | CareLumi Closes Oversubscribed $2.5M Pre-Seed Round"}]}
    assert vet_company(akara, _prefs()).s["round"] == "undisclosed"
