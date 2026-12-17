"""Dashboard Build tab: URL → JD text, background builds, and in-place bullet edits."""

import json
import shutil
import threading
import time
import urllib.error
import urllib.request

import httpx
import pytest

from conftest import FIXTURES, requires_typst
from resumectl.jobs.fetch_url import FetchError, fetch_job_url, parse_json_ld, visible_text

LONG = "Build reliable data pipelines in Python and Kafka. " * 12


# --------------------------------------------------------------------------- fetch_job_url


def _client(pages: dict[str, tuple[int, str]]):
    def handler(req: httpx.Request) -> httpx.Response:
        code, body = pages.get(str(req.url), (404, "nope"))
        return httpx.Response(code, text=body, headers={"content-type": "text/html"})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_json_ld_posting_is_preferred():
    ld = {"@context": "https://schema.org", "@graph": [{"@type": "Organization", "name": "X"},
          {"@type": "JobPosting", "title": "Data Engineer", "hiringOrganization": {"name": "Acme"},
           "description": f"<p>{LONG}</p><ul><li>SQL</li></ul>"}]}
    page = f'<html><head><script type="application/ld+json">{json.dumps(ld)}</script></head><body>menu</body></html>'
    assert parse_json_ld(page)[:2] == ("Data Engineer", "Acme")
    job = fetch_job_url("https://careers.acme.com/jobs/42", client=_client({"https://careers.acme.com/jobs/42": (200, page)}))
    assert (job.title, job.company, job.source) == ("Data Engineer", "Acme", "json-ld")
    assert "Kafka" in job.text and "- SQL" in job.text


def test_page_text_drops_scripts_styles_and_nav():
    page = (f"<html><head><title>Backend Engineer | Acme</title><style>.x{{color:red}}</style></head><body>"
            f"<nav>Home Jobs About</nav><script>var secret = 'tracking';</script><main><h1>Backend</h1><p>{LONG}</p></main>"
            f"<footer>© Acme</footer></body></html>")
    title, text = visible_text(page)
    assert title == "Backend Engineer | Acme"
    assert "tracking" not in text and "color:red" not in text and "Home Jobs" not in text and "© Acme" not in text
    assert "Kafka" in text
    job = fetch_job_url("https://acme.com/j/1", client=_client({"https://acme.com/j/1": (200, page)}))
    assert job.source == "page" and job.title.startswith("Backend Engineer")


def test_thin_or_failing_pages_ask_for_a_paste():
    c = _client({"https://a.com/1": (200, "<html><body><div id=root></div><script>app()</script></body></html>"),
                 "https://a.com/2": (403, "denied")})
    with pytest.raises(FetchError, match="Paste"):
        fetch_job_url("https://a.com/1", client=c)
    with pytest.raises(FetchError, match="403"):
        fetch_job_url("https://a.com/2", client=c)


@pytest.mark.parametrize("url", ["https://www.linkedin.com/jobs/view/123", "https://indeed.com/viewjob?jk=1", "not a url"])
def test_refused_urls(url):
    with pytest.raises(FetchError):
        fetch_job_url(url, client=_client({}))


# --------------------------------------------------------------------------- server


@pytest.fixture
def studio_srv(workspace):
    from resumectl.dashboard import studio
    from resumectl.dashboard.server import make_server

    srv = make_server(workspace, 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", workspace
    srv.shutdown()
    studio.JOBS.clear()


def _get(base, path):
    with urllib.request.urlopen(base + path) as r:
        return json.loads(r.read())


def _post(base, path, body, header=True):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **({"X-Resumectl": "1"} if header else {})})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _seed_build(settings, name="acme_engineer_20261216_120000"):
    """A studio build made from the fixtures, rendered for real."""
    from resumectl.render.page_fit import render_all
    from resumectl.storage import load_tailored

    d = settings.builds_dir / "studio" / name
    d.mkdir(parents=True)
    shutil.copy(FIXTURES / "sample_tailored.json", d / "tailored.json")
    shutil.copy(FIXTURES / "sample_rubric.yaml", d / "rubric.yaml")
    (d / "meta.json").write_text(json.dumps({"id": "abc123", "title": "Engineer", "company": "Acme", "hype": 4, "pages": 1,
                                             "model": "demo", "dry_run": True, "created": "2026-12-16T12:00:00"}))
    render_all(load_tailored(d / "tailored.json"), d)
    return name


def test_studio_rejects_cross_site_and_traversal(studio_srv):
    base, _ = studio_srv
    assert _post(base, "/api/studio/start", {"mode": "title", "title": "x"}, header=False)[0] == 403
    for bad in ("../data", "..", "%2e%2e%2fdata", "a/b"):
        with pytest.raises(urllib.error.HTTPError) as e:
            _get(base, f"/api/studio/build?dir={bad}")
        assert e.value.code == 404
    assert _post(base, "/api/studio/bullet", {"dir": "../../data", "path": "experience.0.0", "text": "x" * 80})[0] == 404


def test_start_validates_input(studio_srv):
    base, _ = studio_srv
    assert _post(base, "/api/studio/start", {"mode": "paste", "jd": "too short"})[0] == 400
    assert _post(base, "/api/studio/start", {"mode": "title"})[0] == 400
    assert _post(base, "/api/studio/start", {"mode": "nope"})[0] == 400


@requires_typst
def test_dry_run_build_end_to_end(studio_srv):
    base, settings = studio_srv
    jd = (FIXTURES / "sample_jd.txt").read_text()
    code, job = _post(base, "/api/studio/start", {"mode": "paste", "jd": jd, "title": "AI Engineer", "company": "Acme",
                                                   "dry_run": True, "hype": 3})
    assert code == 200, job
    for _ in range(240):
        job = _get(base, f"/api/studio/job/{job['id']}")
        if job["status"] in ("done", "error"):
            break
        time.sleep(0.25)
    assert job["status"] == "done", job
    d = settings.builds_dir / "studio" / job["dir"]
    assert (d / "resume.pdf").exists() and (d / "tailored.json").exists() and (d / "jd.txt").read_text() == jd.strip()
    lst = _get(base, "/api/studio")
    assert lst["builds"][0]["dir"] == job["dir"] and lst["running"] is None
    b = _get(base, f"/api/studio/build?dir={job['dir']}")
    assert b["files"]["resume"].startswith("/files/studio/") and b["sections"] and b["audit"]["pages"] >= 1


@requires_typst
def test_bullet_edit_validates_keeps_provenance_and_rerenders(studio_srv):
    from resumectl.storage import load_tailored

    base, settings = studio_srv
    name = _seed_build(settings)
    d = settings.builds_dir / "studio" / name
    before = (d / "tailored.json").read_text()
    orig = load_tailored(d / "tailored.json").experience[0].bullets[0]

    code, err = _post(base, "/api/studio/bullet", {"dir": name, "path": "experience.0.0", "text": "too short"})
    assert code == 400 and "chars" in err["error"]
    assert (d / "tailored.json").read_text() == before  # nothing saved

    text = "Cut p95 API latency 38% by moving hot reads to a Redis cache and batching writes, owned end-to-end."
    mtime = (d / "resume.pdf").stat().st_mtime_ns
    time.sleep(0.01)
    code, data = _post(base, "/api/studio/bullet", {"dir": name, "path": "experience.0.0", "text": text})
    assert code == 200, data
    assert data["sections"][0]["bullets"][0]["text"] == text
    new = load_tailored(d / "tailored.json").experience[0].bullets[0]
    assert new.text == text and new.source_brag_id == orig.source_brag_id and new.source_quote == orig.source_quote
    assert (d / "resume.pdf").stat().st_mtime_ns != mtime
    assert json.loads((d / "meta.json").read_text())["edits"] == 1


@requires_typst
def test_delete_keeps_two_bullets_per_role(studio_srv):
    from resumectl.storage import load_tailored

    base, settings = studio_srv
    name = _seed_build(settings)
    d = settings.builds_dir / "studio" / name
    n = len(load_tailored(d / "tailored.json").experience[0].bullets)
    for _ in range(n - 2):
        code, data = _post(base, "/api/studio/delete", {"dir": name, "path": "experience.0.0"})
        assert code == 200, data
    code, err = _post(base, "/api/studio/delete", {"dir": name, "path": "experience.0.0"})
    assert code == 400 and "at least 2" in err["error"]
    assert len(load_tailored(d / "tailored.json").experience[0].bullets) == 2


# --------------------------------------------------------------------------- interview when the profile doesn't fit

BARBACK_JD = ("Barback wanted for a busy cocktail bar. You will restock ice, glassware and liquor, change kegs, keep the "
              "bar clean, run food and support bartenders during rush. Must lift 50 lbs, work nights and weekends, and "
              "stay calm in a fast-paced environment. Food handler card a plus. ") * 2


def _wait(base, job_id, until=("done", "error", "interview")):
    for _ in range(240):
        j = _get(base, f"/api/studio/job/{job_id}")
        if j["status"] in until:
            return j
        time.sleep(0.25)
    raise AssertionError(j)


@requires_typst
def test_low_coverage_interviews_then_builds_from_your_words_only(studio_srv):
    from resumectl.storage import load_profile, load_tailored

    base, settings = studio_srv
    before_ids = load_profile(settings.profile_path).brag_ids
    code, job = _post(base, "/api/studio/start", {"mode": "paste", "jd": BARBACK_JD, "title": "Barback", "dry_run": True})
    assert code == 200, job
    job = _wait(base, job["id"])
    assert job["status"] == "interview" and job["coverage"]["score"] < 60
    assert job["chat"][0]["role"] == "assistant" and job["chat"][0]["text"]
    studio_dir = settings.builds_dir / "studio"
    assert not studio_dir.exists() or not any(studio_dir.iterdir())  # nothing written until you continue

    said = ["Yes, I worked weekend nights at my uncle's restaurant bar for about a year, restocking ice and glassware.",
            "Around 2022, two shifts a week, I also ran food to tables during the dinner rush."]
    code, j = _post(base, f"/api/studio/job/{job['id']}/reply", {"message": said[0]})
    assert code == 200 and j["status"] == "interview" and not j["entries"]
    code, j = _post(base, f"/api/studio/job/{job['id']}/reply", {"message": said[1]})
    assert code == 200 and j["interview_done"] and len(j["entries"]) == 1
    ent = j["entries"][0]
    assert ent["your_words"] == said

    ent = {**ent, "title": "Barback", "organization": "Uncle's Restaurant", "start_date": "2022", "save": True}
    code, j = _post(base, f"/api/studio/job/{job['id']}/continue", {"entries": [ent]})
    assert code == 200, j
    j = _wait(base, job["id"], ("done", "error"))
    assert j["status"] == "done", j

    prof = load_profile(settings.profile_path)
    new = [b for b in prof.brags if b.id not in before_ids]
    assert len(new) == 1 and new[0].raw_dump == "\n\n".join(said)  # your words, verbatim
    assert new[0].end_date == ""  # never assumed "Present"
    assert list(settings.data_dir.glob("profile.backup-*.yaml"))
    resume = load_tailored(settings.builds_dir / "studio" / j["dir"] / "tailored.json")
    used = {b.source_brag_id for s in resume.experience + resume.projects for b in s.bullets}
    assert used == {new[0].id}  # engineering entries that don't fit were left out
    assert not resume.skills  # nor are skill groups that don't fit (programming languages for a barback)
    meta = json.loads((settings.builds_dir / "studio" / j["dir"] / "meta.json").read_text())
    assert meta["new_brags"] == [new[0].id] and meta["interviewed"]


def test_skipping_with_nothing_relevant_fails_clearly(studio_srv):
    base, settings = studio_srv
    before = settings.profile_path.read_text()
    _, job = _post(base, "/api/studio/start", {"mode": "title", "title": "Barback", "dry_run": True})
    job = _wait(base, job["id"])
    assert job["status"] == "interview"
    code, j = _post(base, f"/api/studio/job/{job['id']}/continue", {"entries": []})
    assert code == 200
    j = _wait(base, job["id"], ("done", "error"))
    assert j["status"] == "error" and "Nothing in your Brag Bank fits" in j["error"]
    assert settings.profile_path.read_text() == before
    code, err = _post(base, f"/api/studio/job/{job['id']}/reply", {"message": "hi"})
    assert code == 400


def test_talk_to_me_first_interviews_even_a_covered_role(studio_srv):
    base, _ = studio_srv
    _, job = _post(base, "/api/studio/start", {"mode": "title", "title": "AI Engineer", "dry_run": True, "interview": True})
    job = _wait(base, job["id"])
    assert job["status"] == "interview" and job["coverage"]["score"] >= 60


def test_confirmed_entries_need_facts_and_never_guess_dates(profile):
    from resumectl.agents.interview_agent import to_brag

    hist = [{"role": "assistant", "text": "q"}, {"role": "user", "text": "I bussed tables at Joe's Diner."}]
    with pytest.raises(ValueError, match="no facts"):
        to_brag({"organization": "Joe's Diner", "title": "Busser", "facts": []}, profile, hist)
    with pytest.raises(ValueError):
        to_brag({"organization": "", "title": "Busser", "facts": ["x"]}, profile, hist)
    b = to_brag({"organization": "Joe's Diner", "title": "Busser", "facts": ["Bussed tables"], "from_messages": [1]}, profile, hist)
    assert b.raw_dump == "I bussed tables at Joe's Diner." and b.start_date == "" and b.end_date == ""
    assert b.id not in profile.brag_ids


# --------------------------------------------------------------------------- ask for changes, layout, role skills


def _tailored():
    from resumectl.storage import load_tailored

    return load_tailored(FIXTURES / "sample_tailored.json")


def test_edits_are_checked_against_your_facts(profile):
    from resumectl.agents.editor_agent import apply_ops
    from resumectl.schemas import EditOp

    r = _tailored()
    acme = r.experience[0]
    n = len(acme.bullets)
    said = ["I also mentored 3 junior engineers on the checkout team every week."]
    ops = [
        # a number that's nowhere in your facts
        EditOp(op="rewrite_bullet", path="experience.0.0",
               text="Cut checkout latency 75% for 9M users by rebuilding the Stripe charge path around idempotency keys."),
        # source quote that isn't in the bank or your messages
        EditOp(op="add_bullet", source_brag_id="acme-checkout-2025", source_quote="led a team of 40 engineers",
               text="Led a 40-person engineering org through the checkout rebuild, hiring and coaching every team lead."),
        # a new fact you just told it: allowed, and kept for the Brag Bank
        EditOp(op="add_bullet", source_brag_id="acme-checkout-2025", source_quote="mentored 3 junior engineers",
               text="Mentored 3 junior engineers on the checkout team weekly, reviewing their payment-path changes."),
        EditOp(op="add_skill", skill="Kubernetes", category="Backend & Infra"),  # never mentioned
        EditOp(op="add_skill", skill="Tailwind", category="Languages & Frontend"),  # in the skills inventory
        EditOp(op="set_summary", text=""),
        EditOp(op="move_entry", path="projects.0", to_index=5),
        EditOp(op="set_layout", value="compact"),
    ]
    res = apply_ops(r, profile, ops, said)
    assert any("number(s) 75, 9" in x for x in res.refused)
    assert any("isn't in your Brag Bank or your messages" in x for x in res.refused)
    assert any("Kubernetes" in x for x in res.refused)
    assert len(acme.bullets) == n + 1 and acme.bullets[-1].text.startswith("Mentored 3")
    assert res.new_facts == [("acme-checkout-2025", said[0])]
    assert any("Tailwind" in s for c in r.skills for s in c.skills) and res.new_skills == []
    assert r.summary is None and res.layout == "compact"
    assert r.experience[0].bullets[0].text != ops[0].text  # refused rewrite left it alone

    # once you say you have it, it goes on (and is flagged to save to your skills)
    res = apply_ops(r, profile, [EditOp(op="add_skill", skill="Kubernetes", category="Backend & Infra")],
                    ["yes, I ran our staging cluster on Kubernetes"])
    assert res.new_skills == [("Backend & Infra", "Kubernetes")]


def test_delete_floor_and_stale_paths(profile):
    from resumectl.agents.editor_agent import apply_ops
    from resumectl.schemas import EditOp

    r = _tailored()  # ledgerlite has 2 bullets
    res = apply_ops(r, profile, [EditOp(op="delete_bullet", path="experience.1.0"),
                                 EditOp(op="remove_entry", path="experience.1"),
                                 EditOp(op="rewrite_bullet", path="experience.1.1", text="x" * 90)], [])
    assert "at least 2" in res.refused[0] and res.applied == ["removed Software Engineer · LedgerLite (YC W22)"]
    assert [e.organization for e in r.experience] == ["Acme Commerce"]
    assert "already removed" in res.refused[-1]  # paths are resolved before anything moves


@requires_typst
def test_auto_layout_fills_a_short_page_and_tightens_a_long_one(tmp_path):
    from resumectl.render.page_fit import auto_layout, render_with

    r = _tailored()
    short = r.model_copy(deep=True)
    short.experience = short.experience[:1]
    short.projects = []
    std = render_with(short, tmp_path / "s1", "standard")
    fit = auto_layout(short, tmp_path / "s2", 1)
    assert fit.output.pages == 1 and fit.name != "standard" and fit.fill > std.fill

    long = r.model_copy(deep=True)
    for e in long.sections():
        e.bullets = e.bullets * 3
    fit = auto_layout(long, tmp_path / "l", 1)
    assert fit.name in ("standard", "compact")  # roomier presets overflowed first


@requires_typst
def test_ask_layout_and_skills_endpoints(studio_srv):
    from resumectl.storage import load_profile, load_tailored

    base, settings = studio_srv
    name = _seed_build(settings)
    d = settings.builds_dir / "studio" / name

    code, data = _post(base, "/api/studio/ask", {"dir": name, "message": "remove the summary and add skill Excel"})
    assert code == 200, data
    r = load_tailored(d / "tailored.json")
    assert r.summary is None and any(s == "Excel" for c in r.skills for s in c.skills)
    assert any(s == "Excel" for v in load_profile(settings.profile_path).skills_inventory.values() for s in v)
    assert list(settings.data_dir.glob("profile.backup-*.yaml"))
    assert data["chat"][-1]["role"] == "assistant" and data["chat"][-1]["applied"]
    assert data["layout"]["auto"] and data["layout"]["fill_pct"]

    code, data = _post(base, "/api/studio/layout", {"dir": name, "layout": "compact"})
    assert code == 200 and data["layout"] == {**data["layout"], "name": "compact", "auto": False}
    assert _post(base, "/api/studio/layout", {"dir": name, "layout": "tiny"})[0] == 400

    code, data = _post(base, "/api/studio/fill", {"dir": name})  # demo: rubric keywords become suggestions
    assert code == 200, data
    meta = json.loads((d / "meta.json").read_text())
    assert meta["skill_suggestions"] and meta["layout_auto"]
    sug = data["suggestions"][0]["skill"]  # keywords nothing in the bank shows: yours to confirm
    code, data = _post(base, "/api/studio/skill", {"dir": name, "skill": sug, "action": "dismiss"})
    assert code == 200 and sug not in [x["skill"] for x in data["suggestions"]]
    code, data = _post(base, "/api/studio/skill", {"dir": name, "skill": "Excel", "action": "remove"})
    assert code == 200 and not any(s == "Excel" for c in data["skills"] for s in c["items"])
    assert _post(base, "/api/studio/skill", {"dir": name, "skill": "Excel", "action": "remove"})[0] == 400
