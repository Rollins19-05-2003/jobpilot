"""Platform concerns: bearer auth, Gmail transport, and the send gate."""
import base64
import email

import pytest

from app import gmail, security
from app.db import OutreachDraft, SessionLocal, sends_today


# ------------------------------------------------------------------ auth

def test_auth_is_off_when_no_token_configured(client):
    assert client.get("/jobs").status_code == 200


def test_token_required_once_configured(client, monkeypatch):
    monkeypatch.setattr("app.config.API_TOKEN", "s3cret")
    assert client.get("/jobs").status_code == 401
    assert client.get("/jobs", headers={"Authorization": "Bearer wrong"}).status_code == 403
    assert client.get("/jobs", headers={"Authorization": "Bearer s3cret"}).status_code == 200


def test_malformed_authorization_header_is_rejected(client, monkeypatch):
    monkeypatch.setattr("app.config.API_TOKEN", "s3cret")
    assert client.get("/jobs", headers={"Authorization": "s3cret"}).status_code == 401
    assert client.get("/jobs", headers={"Authorization": "Basic s3cret"}).status_code == 401


def test_health_stays_public_for_the_platform_probe(client, monkeypatch):
    monkeypatch.setattr("app.config.API_TOKEN", "s3cret")
    assert client.get("/health").status_code == 200


def test_startup_refuses_to_run_unauthenticated_when_required(monkeypatch):
    monkeypatch.setattr("app.config.REQUIRE_AUTH", True)
    monkeypatch.setattr("app.config.API_TOKEN", "")
    with pytest.raises(RuntimeError, match="refusing to start"):
        security.startup_check()


# ----------------------------------------------------------------- gmail

def test_send_is_refused_when_gmail_is_not_configured(monkeypatch):
    monkeypatch.setattr("app.config.GOOGLE_REFRESH_TOKEN", "")
    ok, detail = gmail.send("a@b.com", "s", "b")
    assert ok is False
    assert "not configured" in detail


def test_built_message_is_plain_text_with_no_tracking(monkeypatch):
    monkeypatch.setattr("app.config.GMAIL_SENDER", "me@gmail.com")
    monkeypatch.setattr("app.config.GMAIL_SENDER_NAME", "Sourav Deb")
    raw = gmail.build_message("them@acme.com", "Hello", "Body line")
    msg = email.message_from_bytes(base64.urlsafe_b64decode(raw))
    assert msg["To"] == "them@acme.com"
    assert msg["Subject"] == "Hello"
    assert msg["From"] == "Sourav Deb <me@gmail.com>"
    # Plain text only: no HTML part means no tracking pixel is even possible.
    assert msg.get_content_type() == "text/plain"
    assert not msg.is_multipart()


def test_followup_threads_under_the_original(monkeypatch):
    monkeypatch.setattr("app.config.GMAIL_SENDER", "me@gmail.com")
    raw = gmail.build_message("t@a.com", "Re: x", "b", reply_to_message_id="<abc@mail>")
    msg = email.message_from_bytes(base64.urlsafe_b64decode(raw))
    assert msg["In-Reply-To"] == "<abc@mail>"
    assert msg["References"] == "<abc@mail>"


def test_invalid_recipient_never_reaches_the_transport(monkeypatch):
    monkeypatch.setattr("app.config.GOOGLE_CLIENT_ID", "id")
    monkeypatch.setattr("app.config.GOOGLE_CLIENT_SECRET", "sec")
    monkeypatch.setattr("app.config.GOOGLE_REFRESH_TOKEN", "rt")
    monkeypatch.setattr("app.config.GMAIL_SENDER", "me@gmail.com")
    monkeypatch.setattr("app.gmail.httpx.post",
                        lambda *a, **k: pytest.fail("must not call Gmail"))
    ok, detail = gmail.send("not-an-email", "s", "b")
    assert ok is False
    assert "invalid recipient" in detail


# ------------------------------------------------------------- send gate

@pytest.fixture()
def queued_draft(client):
    client.post("/companies/seed")
    cid = client.post("/contacts", json={
        "company": "Razorpay", "first_name": "Priya", "persona": "recruiter",
        "hook": "payments team", "email": "priya@razorpay.com",
    }).json()["id"]
    with SessionLocal() as s:
        row = OutreachDraft(contact_id=cid, template_version="opening",
                            subject="Backend Engineer", body="Hi Priya,",
                            status="queued", to_email="priya@razorpay.com")
        s.add(row)
        s.commit()
        return row.id


@pytest.fixture()
def gmail_ok(monkeypatch):
    monkeypatch.setattr("app.gmail.configured", lambda: True)
    monkeypatch.setattr("app.outreach.router.gmail.send",
                        lambda to, subject, body, reply_to_message_id="": (True, "gmail-123"))


def test_queue_lists_unsent_drafts(client, queued_draft):
    rows = client.get("/outreach/queue").json()
    assert [r["id"] for r in rows] == [queued_draft]
    assert rows[0]["status"] == "queued"
    assert rows[0]["company"] == "Razorpay"


def test_approve_then_send(client, queued_draft, gmail_ok):
    approved = client.post(f"/outreach/approve/{queued_draft}").json()
    assert approved["status"] == "approved"

    sent = client.post(f"/outreach/send/{queued_draft}").json()
    assert sent["status"] == "sent"
    assert sent["gmail_message_id"] == "gmail-123"
    assert sent["sent_today"] == 1

    # Sending is what starts the follow-up clock.
    contact = client.get("/contacts").json()[0]
    assert contact["status"] == "sent"
    assert contact["date_sent"] is not None


def test_one_click_send_collapses_approval(client, queued_draft, gmail_ok):
    r = client.post(f"/outreach/send/{queued_draft}?approve=true")
    assert r.status_code == 200
    assert r.json()["status"] == "sent"
    assert r.json()["approved_at"] is not None


def test_cannot_send_twice(client, queued_draft, gmail_ok):
    client.post(f"/outreach/send/{queued_draft}?approve=true")
    assert client.post(f"/outreach/send/{queued_draft}?approve=true").status_code == 409


def test_approve_requires_an_email_address(client):
    cid = client.post("/companies/seed") and client.post("/contacts", json={
        "company": "Razorpay", "first_name": "NoEmail", "hook": "h",
    }).json()["id"]
    with SessionLocal() as s:
        row = OutreachDraft(contact_id=cid, template_version="A", subject="s",
                            body="b", status="queued")
        s.add(row)
        s.commit()
        draft_id = row.id
    r = client.post(f"/outreach/approve/{draft_id}")
    assert r.status_code == 400
    assert "no email" in r.json()["detail"]


def test_daily_cap_is_enforced_server_side(client, queued_draft, gmail_ok, monkeypatch):
    monkeypatch.setattr("app.config.MAX_SENDS_PER_DAY", 1)
    assert client.post(f"/outreach/send/{queued_draft}?approve=true").status_code == 200

    # A second draft, same day — the rail must stop it.
    with SessionLocal() as s:
        row = OutreachDraft(contact_id=1, template_version="A", subject="s2",
                            body="b2", status="queued", to_email="x@y.com")
        s.add(row)
        s.commit()
        second = row.id
    r = client.post(f"/outreach/send/{second}?approve=true")
    assert r.status_code == 429
    assert "daily send cap" in r.json()["detail"]


def test_failed_send_marks_the_draft_and_does_not_count(client, queued_draft, monkeypatch):
    monkeypatch.setattr("app.outreach.router.gmail.send",
                        lambda *a, **k: (False, "token expired"))
    r = client.post(f"/outreach/send/{queued_draft}?approve=true")
    assert r.status_code == 502
    with SessionLocal() as s:
        row = s.get(OutreachDraft, queued_draft)
        assert row.status == "failed"
        assert "token expired" in row.error
        assert sends_today(s) == 0, "a failed send must not consume the daily budget"


def test_discarded_draft_leaves_the_queue(client, queued_draft):
    assert client.post(f"/outreach/discard/{queued_draft}").json()["status"] == "discarded"
    assert client.get("/outreach/queue").json() == []


# ------------------------------------------------- LLM transport + retry

def _resp(status: int, text: str = '{"ok": true}'):
    class R:
        status_code = status

        def raise_for_status(self):
            if status >= 400:
                raise RuntimeError(f"HTTP {status}")

        def json(self):
            return {"candidates": [{"content": {"parts": [{"text": text}]}}]}
    return R()


def test_transient_503_is_retried(monkeypatch):
    """A free-tier 503 used to silently lose a draft on the nightly run."""
    from app import llm
    monkeypatch.setattr("app.config.GEMINI_API_KEY", "k")
    monkeypatch.setattr("app.llm.time.sleep", lambda _s: None)
    calls = []

    def flaky(*a, **k):
        calls.append(1)
        return _resp(503) if len(calls) == 1 else _resp(200)

    monkeypatch.setattr("app.llm.httpx.post", flaky)
    assert llm.extract_text(llm.generate("m", "p", temperature=0.2)) == '{"ok": true}'
    assert len(calls) == 2


def test_permanent_error_is_not_retried(monkeypatch):
    """A bad key or malformed prompt will fail identically every time —
    retrying just burns quota and delays the error."""
    from app import llm
    monkeypatch.setattr("app.config.GEMINI_API_KEY", "k")
    monkeypatch.setattr("app.llm.time.sleep", lambda _s: None)
    calls = []
    monkeypatch.setattr("app.llm.httpx.post",
                        lambda *a, **k: calls.append(1) or _resp(403))
    assert llm.generate("m", "p", temperature=0.2) is None
    assert len(calls) == 1


def test_retries_are_bounded(monkeypatch):
    from app import llm
    monkeypatch.setattr("app.config.GEMINI_API_KEY", "k")
    monkeypatch.setattr("app.config.GEMINI_MODEL", "m")   # same model: no fallback
    monkeypatch.setattr("app.llm.time.sleep", lambda _s: None)
    calls = []
    monkeypatch.setattr("app.llm.httpx.post",
                        lambda *a, **k: calls.append(1) or _resp(503))
    assert llm.generate("m", "p", temperature=0.2) is None
    assert len(calls) == llm.MAX_ATTEMPTS


def test_a_down_model_falls_back_to_the_other_one(monkeypatch):
    """gemini-3.5-flash returned 503 on every attempt while the lighter
    scoring model answered fine; one model's capacity must not block the
    whole outreach chain."""
    from app import llm
    monkeypatch.setattr("app.config.GEMINI_API_KEY", "k")
    monkeypatch.setattr("app.config.GEMINI_MODEL", "lite")
    monkeypatch.setattr("app.llm.time.sleep", lambda _s: None)
    seen = []

    def by_model(url, **k):
        seen.append("lite" if "lite" in url else "flash")
        return _resp(200) if "lite" in url else _resp(503)

    monkeypatch.setattr("app.llm.httpx.post", by_model)
    out = llm.extract_text(llm.generate("flash", "p", temperature=0.7))
    assert out == '{"ok": true}'
    assert "lite" in seen, "must have tried the fallback model"


def test_fallback_is_bounded_to_one_extra_model(monkeypatch):
    from app import llm
    monkeypatch.setattr("app.config.GEMINI_API_KEY", "k")
    monkeypatch.setattr("app.config.GEMINI_MODEL", "lite")
    monkeypatch.setattr("app.llm.time.sleep", lambda _s: None)
    calls = []
    monkeypatch.setattr("app.llm.httpx.post",
                        lambda *a, **k: calls.append(1) or _resp(503))
    assert llm.generate("flash", "p", temperature=0.2) is None
    assert len(calls) == llm.MAX_ATTEMPTS * 2, "one retry budget per model, no more"


def test_malformed_envelope_returns_none(monkeypatch):
    from app import llm
    assert llm.extract_text({"unexpected": "shape"}) is None
    assert llm.extract_text(None) is None


def test_no_api_key_short_circuits(monkeypatch):
    from app import llm
    monkeypatch.setattr("app.config.GEMINI_API_KEY", "")
    monkeypatch.setattr("app.llm.httpx.post",
                        lambda *a, **k: pytest.fail("must not call without a key"))
    assert llm.generate("m", "p", temperature=0.2) is None


# ------------------------------------------------------------- the digest

def _job(score: int, title: str = "Backend Engineer") -> dict:
    return {"title": title, "company": "Acme", "fit_score": score,
            "verdict": "good", "matched_skills": ["Python"], "gaps": [],
            "url": "https://x.test/1"}


def test_header_counts_only_what_arrived_in_the_window():
    """It used to be handed the count of every job on file, so a morning that
    found nothing still announced '171 new matching roles'."""
    from app import telegram
    text = telegram.build_digest([_job(90)], new_count=0, strong_total=19)
    assert "Nothing new overnight" in text
    assert "171" not in text and "1 new" not in text


def test_strong_count_is_the_whole_search_not_the_visible_list():
    """Counting strong fits inside the eight shown caps the figure at eight
    and describes the list rather than the search."""
    from app import telegram
    text = telegram.build_digest([_job(90)], new_count=1, strong_total=19)
    assert "<b>19</b> strong" in text
    assert "<b>1</b> strong" not in text


def test_singular_and_plural_read_correctly():
    from app import telegram
    one = telegram.build_digest([_job(90)], new_count=1, strong_total=1)
    many = telegram.build_digest([_job(90)], new_count=4, strong_total=19)
    assert "<b>1</b> new role " in one and "strong fit open" in one
    assert "<b>4</b> new roles " in many and "strong fits open" in many


def test_fallback_list_says_it_is_a_fallback():
    """An unlabelled fallback is indistinguishable from a fresh find, which
    is the whole failure this guards against."""
    from app import telegram
    stale = telegram.build_digest([_job(90)], 0, 19, is_new=False)
    fresh = telegram.build_digest([_job(90)], 1, 19, is_new=True)
    assert "still open" in stale
    assert "still open" not in fresh


def test_digest_reports_new_jobs_not_the_whole_table(client, monkeypatch):
    """End to end against the DB: an old job must not be counted as new."""
    from datetime import datetime, timedelta, timezone

    from app import main as main_mod
    from app.db import Job, SessionLocal

    sent = {}
    monkeypatch.setattr("app.telegram.send", lambda t: sent.setdefault("text", t) or True)

    now = datetime.now(timezone.utc)
    with SessionLocal() as s:
        s.add(Job(dedup_hash="old-row", source="x", company="Old", title="Old Role",
                  url="https://x.test/old", fit_score=80, status="found",
                  created_at=now - timedelta(days=9)))
        s.add(Job(dedup_hash="new-row", source="x", company="New", title="New Role",
                  url="https://x.test/new", fit_score=90, status="found",
                  created_at=now - timedelta(hours=2)))
        s.commit()

    out = main_mod.digest()
    assert out["new"] == 1, "the nine-day-old row must not count as new"
    assert out["strong_open"] == 2, "both are strong fits and both are still open"
    assert "<b>1</b> new role " in sent["text"]
    assert "New Role" in sent["text"]


def test_a_quiet_morning_still_points_somewhere(client, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from app import main as main_mod
    from app.db import Job, SessionLocal

    sent = {}
    monkeypatch.setattr("app.telegram.send", lambda t: sent.setdefault("text", t) or True)
    with SessionLocal() as s:
        s.add(Job(dedup_hash="quiet-row", source="x", company="Old", title="Still Open",
                  url="https://x.test/o", fit_score=88, status="found",
                  created_at=datetime.now(timezone.utc) - timedelta(days=5)))
        s.commit()

    out = main_mod.digest()
    assert out["new"] == 0
    assert out["jobs_in_digest"] == 1, "a quiet morning should not send an empty message"
    assert "Nothing new overnight" in sent["text"]
    assert "still open" in sent["text"]
    assert "Still Open" in sent["text"]
