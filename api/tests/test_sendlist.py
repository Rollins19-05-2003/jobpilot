"""The paste-and-send path: bulk drafting, then a flat list you can act on.

This is the flow for someone who wants the emails in their hand rather than
sent for them, so it must work with no Gmail credentials at all.
"""
import csv
import io

import pytest

from app.db import Contact, OutreachDraft, SessionLocal


@pytest.fixture()
def two_drafts(client):
    client.post("/companies/seed")
    cid = client.post("/contacts", json={
        "company": "Razorpay", "first_name": "Priya", "last_name": "Sharma",
        "persona": "recruiter", "hook": "payments", "email": "priya@razorpay.com",
    }).json()["id"]
    with SessionLocal() as s:
        s.get(Contact, cid).role_title = "Engineering Manager"
        s.add(OutreachDraft(contact_id=cid, template_version="opening",
                            subject="Backend Engineer", body="Hi Priya,\nLine two.",
                            status="queued", to_email="priya@razorpay.com"))
        # Unusable row: the draft has no to_email AND the contact has no
        # email to fall back to. (A draft missing only to_email is still
        # sendable — as_dict() falls back to the contact's address.)
        nobody = Contact(company_id=s.get(Contact, cid).company_id,
                         first_name="No", last_name="Email", email="",
                         persona="recruiter")
        s.add(nobody)
        s.flush()
        s.add(OutreachDraft(contact_id=nobody.id, template_version="opening",
                            subject="No address", body="b", status="queued",
                            to_email=""))
        s.commit()
    return cid


def test_send_list_has_everything_needed_to_send_by_hand(client, two_drafts):
    rows = client.get("/outreach/send-list").json()
    assert len(rows) == 1, "the address-less draft must be excluded"
    r = rows[0]
    for field in ("company", "contact", "email", "subject", "body", "role_title"):
        assert r[field], f"{field} missing — the row is not actionable"
    assert r["email"] == "priya@razorpay.com"
    assert "\n" in r["body"], "body must survive intact, newlines and all"


def test_send_list_needs_no_gmail_configuration(client, two_drafts, monkeypatch):
    """The whole point of this path is that it works without send access."""
    monkeypatch.setattr("app.config.GOOGLE_REFRESH_TOKEN", "")
    assert client.get("/outreach/send-list").status_code == 200


def test_send_list_can_be_filtered_to_one_opening(client, two_drafts):
    assert client.get("/outreach/send-list?job_id=99999").json() == []


def test_csv_is_excel_safe(client, two_drafts):
    r = client.get("/outreach/send-list.csv")
    assert r.status_code == 200
    assert "text/csv" in r.headers["content-type"]
    assert "attachment" in r.headers["content-disposition"]
    text = r.content.decode("utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(text)))
    assert len(rows) == 1
    # A body containing a newline must round-trip as ONE field, not two rows.
    assert rows[0]["body"] == "Hi Priya,\nLine two."
    assert rows[0]["email"] == "priya@razorpay.com"


def test_csv_starts_with_a_bom_so_excel_reads_utf8(client, two_drafts):
    assert client.get("/outreach/send-list.csv").content.startswith(b"\xef\xbb\xbf")


# ------------------------------------------------------- bulk autopilot

def test_bulk_rejects_an_empty_selection(client):
    assert client.post("/autopilot/jobs", json={"job_ids": []}).status_code == 422


def test_bulk_caps_the_selection_size(client):
    """25 jobs x 3 contacts is already most of a monthly Hunter budget."""
    r = client.post("/autopilot/jobs", json={"job_ids": list(range(100))})
    assert r.status_code == 422


def test_bulk_reports_unknown_job_ids_instead_of_failing(client):
    r = client.post("/autopilot/jobs", json={"job_ids": [999999]})
    assert r.status_code == 200
    assert r.json()["missing_job_ids"] == [999999]
    assert r.json()["queued"] == 0


def test_bulk_stops_once_the_sourcing_budget_is_gone(client, monkeypatch):
    """Without this the run logs the same exhaustion error per remaining job
    and looks like many failures instead of one spent budget."""
    from app.sourcing import registry
    client.post("/ingest")
    monkeypatch.setattr(registry, "any_budget_left", lambda s: False)
    monkeypatch.setattr("app.sourcing.router.autopilot.run_for_job",
                        lambda *a, **k: pytest.fail("must not run with no budget"))
    with SessionLocal() as s:
        from app.db import Job
        s.add(Job(dedup_hash="h1", source="x", company="C", title="T",
                  location="Bengaluru", url="u", jd_text=""))
        s.commit()
        jid = s.query(Job).first().id
    r = client.post("/autopilot/jobs", json={"job_ids": [jid]})
    assert r.status_code == 200
    assert "budget exhausted" in r.json()["runs"][0]["skipped"][0]["reason"]


def test_bulk_reports_credits_spent(client, monkeypatch):
    from app.sourcing import registry
    monkeypatch.setattr(registry, "any_budget_left", lambda s: True)
    seq = iter([{"hunter": 50}, {"hunter": 47}])
    monkeypatch.setattr(registry, "remaining_budget", lambda s: next(seq))
    monkeypatch.setattr("app.sourcing.router.autopilot.run_for_job",
                        lambda s, j, **k: {"job_id": j.id, "job_title": j.title,
                                           "company": j.company, "found": 3,
                                           "queued": 2, "contacts": [], "skipped": []})
    with SessionLocal() as s:
        from app.db import Job
        s.add(Job(dedup_hash="h2", source="x", company="C2", title="T2",
                  location="Bengaluru", url="u", jd_text=""))
        s.commit()
        jid = s.query(Job).filter_by(dedup_hash="h2").first().id
    body = client.post("/autopilot/jobs", json={"job_ids": [jid]}).json()
    assert body["credits_spent"] == {"hunter": 3}
    assert body["credits_remaining"] == {"hunter": 47}
    assert body["queued"] == 2
