"""Phase 1 gate: ATS parsers against recorded JSON, and the job store (dedupe, status, caps)."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from resumectl.jobs import sources
from resumectl.jobs.schemas import JobPosting
from resumectl.jobs.store import JobStore, dedupe_key

from conftest import FIXTURES

ATS_DIR = FIXTURES / "ats"


def load(name):
    return json.loads((ATS_DIR / name).read_text())


@pytest.mark.parametrize(
    "ats,file",
    [
        ("greenhouse", "greenhouse.json"),
        ("lever", "lever.json"),
        ("ashby", "ashby.json"),
        ("workable", "workable.json"),
        ("smartrecruiters", "smartrecruiters.json"),
    ],
)
def test_parsers_produce_complete_postings(ats, file):
    jobs = sources.PARSERS[ats]("acme", load(file))
    assert jobs, f"{ats}: no jobs parsed"
    for j in jobs:
        assert j.ats == ats and j.job_id and j.title
        assert j.url.startswith("https://") and j.apply_url.startswith("https://")
        assert "<div" not in j.description_text and "&lt;" not in j.description_text
        if ats != "smartrecruiters":  # SR descriptions come from the per-posting call
            assert len(j.description_text) > 200


def test_greenhouse_double_escaped_html_becomes_text():
    raw = "&lt;h2&gt;About&lt;/h2&gt;&lt;ul&gt;&lt;li&gt;Python &amp;amp; Go&lt;/li&gt;&lt;/ul&gt;"
    text = sources.html_to_text(raw)
    assert "About" in text and "- Python & Go" in text and "<" not in text


def test_smartrecruiters_detail_fills_description():
    detail = load("smartrecruiters_posting.json")
    desc = sources.sr_description(detail)
    assert len(desc) > 100 and "<" not in desc


def test_fetch_board_uses_mock_transport_and_handles_404():
    gh = load("greenhouse.json")

    def handler(request: httpx.Request) -> httpx.Response:
        if "/boards/acme/" in request.url.path:
            return httpx.Response(200, json=gh)
        return httpx.Response(404, json={"status": 404})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert len(sources.fetch_board("greenhouse", "acme", client)) == len(gh["jobs"])
    assert sources.fetch_board("greenhouse", "nope", client) is None


def test_lever_not_found_body_is_none():
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": False, "error": "Document not found"})))
    assert sources.fetch_board("lever", "ghost", client) is None


def _job(i, company="Acme", title="AI Engineer", ats="greenhouse", token="acme"):
    return JobPosting(
        ats=ats, company_token=token, company_name=company, job_id=str(i), title=title,
        url=f"https://x/{i}", apply_url=f"https://x/{i}/apply", description_text="desc",
    )


def test_dedupe_across_ids_and_ats(tmp_path):
    with JobStore(tmp_path / "jobs.db") as st:
        s1 = st.upsert_jobs([_job(1), _job(2, title="Backend Engineer")])
        assert (s1.new, s1.duplicates) == (2, 0)
        # same company+title posted again under another id / another ATS → duplicate
        s2 = st.upsert_jobs([_job(3, title="AI Engineer (Remote)"), _job(9, ats="lever", token="acme-inc", company="Acme, Inc.")])
        assert s2.duplicates == 2 and s2.new == 0
        # same key → update, not new
        s3 = st.upsert_jobs([_job(1)])
        assert s3.updated == 1
        assert len(st.jobs()) == 2


def test_dedupe_key_normalizes():
    assert dedupe_key("Acme Inc.", "Sr. AI Engineer (Remote)") == dedupe_key("acme", "Senior AI Engineer")


def test_status_events_and_caps(tmp_path):
    with JobStore(tmp_path / "jobs.db") as st:
        st.upsert_jobs([_job(1), _job(2, title="ML Engineer"), _job(3, company="Other", title="ML Engineer")])
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        old = (datetime.now(timezone.utc) - timedelta(days=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
        st.set_status("greenhouse:acme:1", "submitted", "ok", applied_at=now)
        st.set_status("greenhouse:acme:2", "submitted", "ok", applied_at=old)
        assert st.submitted_today() == 1
        assert st.company_applications("ACME") == 1  # the 40-day-old one is outside the window
        assert [e["status"] for e in st.events("greenhouse:acme:1")] == ["discovered", "submitted"]
        with pytest.raises(ValueError):
            st.set_status("greenhouse:acme:3", "scored", bogus=1)


def test_closed_postings_are_hidden(tmp_path):
    with JobStore(tmp_path / "jobs.db") as st:
        st.upsert_jobs([_job(1), _job(2, title="ML Engineer")])
        assert st.mark_closed_missing("greenhouse", "acme", {"greenhouse:acme:1"}) == 1
        assert [j.job_id for j in st.jobs()] == ["1"]


def test_ashby_hybrid_is_not_remote():
    payload = {"jobs": [
        {"id": "1", "title": "A", "isRemote": True, "workplaceType": "Hybrid", "location": "SF", "jobUrl": "https://j/1", "applyUrl": "https://j/1/application"},
        {"id": "2", "title": "B", "isRemote": True, "workplaceType": "Remote", "location": "US", "jobUrl": "https://j/2", "applyUrl": "https://j/2/application"},
    ]}
    a, b = sources.parse_ashby("acme", payload)
    assert (a.remote, b.remote) == (False, True)
