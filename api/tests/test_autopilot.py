"""The autopilot chain: opening -> people -> grounded hook -> draft -> queue."""
import json

import pytest

from app.db import Company, Contact, Job, OutreachDraft, SessionLocal, upsert_job
from app.outreach import autopilot
from app.sourcing.base import SourcedPerson


@pytest.fixture()
def job(client):
    with SessionLocal() as s:
        j = upsert_job(s, source="ashby", company="Sarvam",
                       title="Backend Engineer, API Team", location="Bengaluru",
                       url="https://x/1", jd_text="Python, FastAPI, gRPC at scale")
        s.commit()
        return j.id


def _person(**kw) -> SourcedPerson:
    base = dict(provider="apollo", provider_id="p1", first_name="Priya",
                last_name="Sharma", title="Engineering Manager, API",
                linkedin_url="https://linkedin.com/in/priya",
                email="priya@sarvam.ai", email_status="verified",
                company_name="Sarvam", profile={"experience": [{"company": "Sarvam"}]})
    base.update(kw)
    return SourcedPerson(**base)


@pytest.fixture()
def wired(monkeypatch):
    """Stub the providers and both LLM calls; return the captured prompts."""
    prompts: dict = {"hook": [], "draft": []}

    monkeypatch.setattr(autopilot.registry, "available_providers", lambda: ["apollo"])
    monkeypatch.setattr(autopilot.registry, "search_people",
                        lambda **kw: [_person()])
    monkeypatch.setattr(autopilot.registry, "enrich_person",
                        lambda person, session: person)

    def fake_hook(profile, contact, company, job=None):
        prompts["hook"].append((contact, job))
        return {"hook": "Saw the API team is hiring for gRPC work",
                "basis": "job description mentions gRPC"}

    def fake_draft(profile, contact, company, version, original=None, job=None):
        prompts["draft"].append({"version": version, "contact": contact, "job": job})
        return {"subject": "Backend Engineer, API Team", "body": "Hi Priya, ..."}

    monkeypatch.setattr(autopilot.hooks, "generate_hook", fake_hook)
    monkeypatch.setattr(autopilot.drafter, "draft", fake_draft)
    return prompts


# ------------------------------------------------------------ happy path

def test_autopilot_queues_a_draft_for_an_opening(client, job, wired):
    with SessionLocal() as s:
        result = autopilot.run_for_job(s, s.get(Job, job))
        s.commit()

    assert result["found"] == 1
    assert result["queued"] == 1
    entry = result["contacts"][0]
    assert entry["name"] == "Priya Sharma"
    assert entry["hook_auto"] is True

    with SessionLocal() as s:
        draft = s.query(OutreachDraft).one()
        assert draft.status == "queued", "autopilot must never auto-send"
        assert draft.job_id == job
        assert draft.template_version == "opening"
        assert draft.to_email == "priya@sarvam.ai"
        contact = s.get(Contact, draft.contact_id)
        assert contact.hook_auto is True
        assert "gRPC" in contact.hook
        assert "hook basis" in (contact.notes or "")


def test_autopilot_passes_the_opening_into_both_llm_calls(client, job, wired):
    with SessionLocal() as s:
        autopilot.run_for_job(s, s.get(Job, job))
        s.commit()
    # The hook must see the JD, otherwise it can't be specific to the role.
    assert wired["hook"][0][1]["title"] == "Backend Engineer, API Team"
    drafted = wired["draft"][0]
    assert drafted["version"] == "opening"
    assert drafted["job"]["title"] == "Backend Engineer, API Team"
    assert drafted["contact"]["hook"]


def test_autopilot_creates_a_company_row_for_an_unknown_employer(client, job, wired):
    with SessionLocal() as s:
        assert s.query(Company).filter(Company.name == "Sarvam").first() is None
        autopilot.run_for_job(s, s.get(Job, job))
        s.commit()
        company = s.query(Company).filter(Company.name == "Sarvam").one()
        assert company.status == "outreaching"


# --------------------------------------------------------- the guard rails

def test_no_grounded_hook_means_no_draft(client, job, monkeypatch, wired):
    """A hook the model can't ground is a hallucination about a real person.
    Skipping is the correct outcome, not writing something vague."""
    monkeypatch.setattr(autopilot.hooks, "generate_hook",
                        lambda *a, **k: None)
    with SessionLocal() as s:
        result = autopilot.run_for_job(s, s.get(Job, job))
        s.commit()
    assert result["queued"] == 0
    assert "no grounded hook" in result["skipped"][0]["reason"]
    with SessionLocal() as s:
        assert s.query(OutreachDraft).count() == 0


def test_person_without_an_email_is_skipped(client, job, monkeypatch, wired):
    monkeypatch.setattr(autopilot.registry, "search_people",
                        lambda **kw: [_person(email="", email_status="unavailable")])
    with SessionLocal() as s:
        result = autopilot.run_for_job(s, s.get(Job, job))
        s.commit()
    assert result["queued"] == 0
    assert result["skipped"][0]["reason"] == "no email available"


def test_autopilot_is_idempotent_for_the_same_opening(client, job, wired):
    with SessionLocal() as s:
        autopilot.run_for_job(s, s.get(Job, job))
        s.commit()
    with SessionLocal() as s:
        second = autopilot.run_for_job(s, s.get(Job, job))
        s.commit()
    assert second["queued"] == 0
    assert "already queued" in second["skipped"][0]["reason"]
    with SessionLocal() as s:
        assert s.query(OutreachDraft).count() == 1
        assert s.query(Contact).count() == 1, "must reuse the contact, not duplicate"


def test_no_providers_configured_reports_instead_of_raising(client, job, monkeypatch):
    monkeypatch.setattr(autopilot.registry, "available_providers", lambda: [])
    with SessionLocal() as s:
        result = autopilot.run_for_job(s, s.get(Job, job))
    assert result["queued"] == 0
    assert "no sourcing provider configured" in result["skipped"][0]["reason"]


def test_manual_hook_is_not_overwritten(client, job, wired):
    """If you wrote the hook yourself, the LLM must not replace it."""
    with SessionLocal() as s:
        company = Company(name="Sarvam", priority="high")
        s.add(company)
        s.flush()
        s.add(Contact(company_id=company.id, first_name="Priya", last_name="Sharma",
                      linkedin_url="https://linkedin.com/in/priya",
                      email="priya@sarvam.ai", hook="my own hand-written hook"))
        s.commit()
    with SessionLocal() as s:
        autopilot.run_for_job(s, s.get(Job, job))
        s.commit()
        contact = s.query(Contact).one()
        assert contact.hook == "my own hand-written hook"
        assert not contact.hook_auto


# ------------------------------------------------------------- daily mode

def test_run_daily_only_touches_strong_fits(client, wired):
    with SessionLocal() as s:
        strong = upsert_job(s, source="ashby", company="Sarvam", title="Backend Engineer",
                            location="Bengaluru", url="u1", jd_text="jd")
        weak = upsert_job(s, source="ashby", company="Other", title="Backend Engineer",
                          location="Pune", url="u2", jd_text="jd")
        strong.fit_score, weak.fit_score = 88, 30
        s.commit()
        result = autopilot.run_daily(s, max_jobs=5)
        s.commit()
    assert result["jobs_processed"] == 1
    assert result["runs"][0]["company"] == "Sarvam"


def test_run_daily_respects_max_jobs(client, wired):
    with SessionLocal() as s:
        for i in range(4):
            j = upsert_job(s, source="ashby", company=f"Co{i}", title="Backend Engineer",
                           location="Bengaluru", url=f"u{i}", jd_text="jd")
            j.fit_score = 90
        s.commit()
        result = autopilot.run_daily(s, max_jobs=2)
        s.commit()
    assert result["jobs_processed"] == 2


# ------------------------------------------------------------ domain logic

@pytest.mark.parametrize("careers_url,expected", [
    ("https://boards.greenhouse.io/groww", ""),       # ATS host, not the employer
    ("https://jobs.lever.co/cred", ""),
    ("https://www.google.com/about/careers", "google.com"),
    ("", ""),
])
def test_domain_extraction_ignores_ats_hosts(careers_url, expected):
    company = Company(name="X", careers_url=careers_url, domain="")
    assert autopilot.domain_for(company) == expected


def test_explicit_domain_beats_careers_url():
    company = Company(name="X", domain="sarvam.ai",
                      careers_url="https://jobs.ashbyhq.com/sarvam")
    assert autopilot.domain_for(company) == "sarvam.ai"
