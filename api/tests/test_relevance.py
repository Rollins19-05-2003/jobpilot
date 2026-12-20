"""Relevance and recency filtering.

These guard the two bugs that made the funnel useless: "Remote" at a US
company matching an India-based search, and a six-month-old listing looking
fresh because the crawler had only just noticed it.
"""
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.ingest import sources as S

TARGETS = {
    "keywords_title": ["backend", "software engineer", "sde", "python", " api "],
    "exclude_title": [" staff ", " principal ", " manager ", " lead ", " director "],
    "keywords_location": ["bangalore", "bengaluru", "india", "gurugram", "pune"],
    "remote_global_tokens": ["global", "worldwide", "anywhere", "apac", "asia"],
}


# ------------------------------------------------------------- location

@pytest.mark.parametrize("location", [
    "Bengaluru", "Bangalore, IND", "Remote - India", "Gurugram",
    "Remote", "Remote (Global)", "Remote, APAC", "",
])
def test_reachable_locations_pass(location):
    assert S._location_ok(location, TARGETS) is True


@pytest.mark.parametrize("location", [
    "Remote US", "Remote - US", "US - Remote", "Remote, AMER",
    "Remote - Estonia", "Remote - Ireland", "Remote - US: Select locations",
    "San Francisco, CA", "London, UK", "Singapore",
])
def test_unreachable_locations_are_dropped(location):
    """A region blocklist leaked every one of these. The allowlist must not."""
    assert S._location_ok(location, TARGETS) is False


def test_india_named_alongside_a_foreign_city_still_passes():
    # Multi-location postings are common and genuinely open to Bangalore.
    assert S._location_ok("San Francisco, CA; Bengaluru, India", TARGETS) is True


# ---------------------------------------------------------------- title

@pytest.mark.parametrize("title", [
    "Backend Engineer", "Software Engineer II", "SDE-1, Python",
    "SDE2 Backend", "API Platform Engineer", "Senior Backend Engineer",
])
def test_reachable_titles_pass(title):
    assert S._title_ok(title, TARGETS) is True


@pytest.mark.parametrize("title", [
    "Staff Software Engineer", "Principal Engineer, Backend",
    "Manager, Software Engineering", "Analytics Lead, Full Stack",
    "Engineering Director", "Marketing Manager",
])
def test_out_of_reach_or_off_profile_titles_are_dropped(title):
    """Seniority is filtered at ingest, not by the scorer: a Staff role wants
    8-12 years and would burn free-tier quota to be rejected every day."""
    assert S._title_ok(title, TARGETS) is False


@pytest.mark.parametrize("title", ["Rapid Response Specialist", "Capital Markets Associate"])
def test_api_keyword_does_not_match_inside_words(title):
    assert S._title_ok(title, TARGETS) is False


def test_punctuation_does_not_hide_a_seniority_word():
    """"Manager," is not " manager " until punctuation is normalised."""
    assert S._title_ok("Manager, Platform", TARGETS) is False


# ----------------------------------------------------------------- date

def test_parses_iso_and_epoch_millis():
    assert S._parse_date("2026-04-17T11:46:39.214+00:00").year == 2026
    assert S._parse_date("2026-12-16T11:10:34-05:00").tzinfo is not None
    assert S._parse_date(1757916149833).year == 2025          # Lever epoch ms
    assert S._parse_date("2026-04-17T11:46:39Z").month == 4


@pytest.mark.parametrize("bad", [None, "", "not a date", {}, []])
def test_unparseable_dates_become_none(bad):
    assert S._parse_date(bad) is None


def test_unknown_date_is_not_treated_as_stale():
    """Dropping a job because its timestamp was oddly formatted is the wrong
    failure — an unknown date means 'let the scorer decide'."""
    assert S._is_fresh(None, 30) is True


def test_old_postings_are_dropped_and_fresh_ones_kept():
    now = datetime.now(timezone.utc)
    assert S._is_fresh(now - timedelta(days=5), 30) is True
    assert S._is_fresh(now - timedelta(days=200), 30) is False
    assert S._is_fresh(now - timedelta(days=200), 0) is True   # 0 disables the gate


# ------------------------------------------------ end-to-end via fetch

def _client(payload):
    return httpx.Client(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json=payload)))


def test_greenhouse_captures_publication_date_not_crawl_time():
    payload = {"jobs": [{
        "title": "Backend Engineer", "location": {"name": "Bengaluru"},
        "absolute_url": "https://x/1", "content": "<p>Python</p>",
        "first_published": "2026-12-01T10:00:00+00:00",
        "updated_at": "2026-12-19T10:00:00+00:00",
    }]}
    with _client(payload) as c:
        rows = S.fetch_greenhouse("acme", TARGETS, c)
    assert len(rows) == 1
    # first_published, not updated_at: a typo fix must not reset the clock.
    assert rows[0]["posted_at"].day == 1


def test_fetch_all_drops_stale_and_sorts_newest_first(monkeypatch):
    now = datetime.now(timezone.utc)
    rows = [
        {"source": "a", "company": "C", "title": "t", "location": "Bengaluru",
         "url": "u", "jd_text": "", "posted_at": now - timedelta(days=20)},
        {"source": "a", "company": "C", "title": "t", "location": "Bengaluru",
         "url": "u", "jd_text": "", "posted_at": now - timedelta(days=2)},
        {"source": "a", "company": "C", "title": "t", "location": "Bengaluru",
         "url": "u", "jd_text": "", "posted_at": now - timedelta(days=400)},
    ]
    monkeypatch.setattr(S, "fetch_greenhouse", lambda s, t, c: rows)
    out = S.fetch_all({"greenhouse": ["x"], "max_age_days": 30})
    assert len(out) == 2, "the 400-day-old posting must not survive"
    assert out[0]["posted_at"] > out[1]["posted_at"], "newest first"


def test_adzuna_is_skipped_without_credentials(monkeypatch):
    monkeypatch.setattr("app.config.ADZUNA_APP_ID", "")
    monkeypatch.setattr("app.config.ADZUNA_APP_KEY", "")
    with _client({}) as c:
        assert S.fetch_adzuna("backend", TARGETS, c) == []


def test_adzuna_parses_india_results_when_keyed(monkeypatch):
    monkeypatch.setattr("app.config.ADZUNA_APP_ID", "id")
    monkeypatch.setattr("app.config.ADZUNA_APP_KEY", "key")
    payload = {"results": [{
        "title": "Backend Engineer", "company": {"display_name": "Acme"},
        "location": {"display_name": "Bengaluru, Karnataka"},
        "redirect_url": "https://adzuna/1", "description": "Python and FastAPI",
        "created": "2026-12-15T09:00:00Z",
    }]}
    with _client(payload) as c:
        rows = S.fetch_adzuna("backend engineer", TARGETS, c)
    assert len(rows) == 1
    assert rows[0]["source"] == "adzuna"
    assert rows[0]["company"] == "Acme"
    assert rows[0]["posted_at"].day == 15


def test_display_name_overrides_the_slug():
    assert S._company_name("openai", {"display_names": {"openai": "OpenAI"}}) == "OpenAI"
    assert S._company_name("hevo-data", {}) == "Hevo Data"


# ------------------------------------------- JSearch v2 (live-verified)

JSEARCH_V2 = {
    "status": "OK",
    "data": {
        "cursor": "abc",
        "jobs": [{
            "job_title": "Backend Developer (Python, FastAPI)",
            "employer_name": "VettedBench",
            "job_city": "Bengaluru", "job_state": "Karnataka", "job_country": "IN",
            "job_location": "Bengaluru, Karnataka",
            "job_apply_link": "https://in.linkedin.com/jobs/view/123",
            "job_description": "FastAPI and Postgres",
            "job_posted_at_datetime_utc": "2026-12-18T00:00:00.000Z",
            "job_is_remote": False,
        }],
    },
}


def _keyed(monkeypatch, payload, status=200):
    monkeypatch.setattr("app.config.RAPIDAPI_KEY", "k")
    return httpx.Client(transport=httpx.MockTransport(
        lambda req: httpx.Response(status, json=payload)))


def test_jsearch_parses_the_v2_envelope(monkeypatch):
    """v2 wraps the list as data.jobs; the old endpoint returned data as a
    bare list. Parsing only the old shape yielded a silent zero."""
    with _keyed(monkeypatch, JSEARCH_V2) as c:
        rows = S.fetch_jsearch("backend bangalore", TARGETS, c)
    assert len(rows) == 1
    assert rows[0]["company"] == "VettedBench"
    assert rows[0]["location"] == "Bengaluru, Karnataka"   # not "Bengaluru, IN"
    assert rows[0]["posted_at"].day == 18


def test_jsearch_still_accepts_the_old_bare_list(monkeypatch):
    """Endpoint rollbacks happen; don't let one return zero jobs silently."""
    payload = {"data": [{
        "job_title": "Backend Engineer", "employer_name": "Acme",
        "job_city": "Bengaluru", "job_country": "IN",
        "job_apply_link": "https://x", "job_description": "d",
    }]}
    with _keyed(monkeypatch, payload) as c:
        rows = S.fetch_jsearch("backend", TARGETS, c)
    assert len(rows) == 1 and rows[0]["company"] == "Acme"


def test_jsearch_marks_remote_roles_in_the_location(monkeypatch):
    payload = {"data": {"jobs": [dict(JSEARCH_V2["data"]["jobs"][0],
                                      job_is_remote=True,
                                      job_location="Bengaluru, Karnataka")]}}
    with _keyed(monkeypatch, payload) as c:
        rows = S.fetch_jsearch("backend", TARGETS, c)
    assert "Remote" in rows[0]["location"]


@pytest.mark.parametrize("status,reason", [(403, "not subscribed"), (404, "endpoint moved")])
def test_jsearch_reports_the_two_failure_modes_distinctly(monkeypatch, caplog, status, reason):
    """403 and 404 mean different fixes — a subscription vs an endpoint
    rename. Both used to surface as one generic warning."""
    with _keyed(monkeypatch, {}, status=status) as c:
        with caplog.at_level("ERROR"):
            assert S.fetch_jsearch("backend", TARGETS, c) == []
    assert any(str(status) in r.getMessage() for r in caplog.records), \
        f"{reason} must be logged distinctly"


def test_credentials_are_redacted_from_error_logs():
    """An Adzuna 401 put the live app_key into the error line, because httpx
    embeds the full URL in the exception text as well as its request log."""
    msg = S._safe(RuntimeError(
        "Client error '401 Unauthorized' for url "
        "'https://api.adzuna.com/v1/api/jobs/in/search/1"
        "?app_id=34c4fae0&app_key=67401277159748d0a1329d4a1098970c&what=python'"))
    assert "67401277159748d0a1329d4a1098970c" not in msg
    assert "34c4fae0" not in msg
    assert "<redacted>" in msg
    assert "401 Unauthorized" in msg, "the useful part must survive"


# ------------------------------------- Adzuna: on-demand, never scheduled

def test_adzuna_does_not_run_on_a_default_ingest(client, monkeypatch):
    """Adzuna grants 25 calls in TOTAL. On a daily cron that is gone inside a
    week, after which every run logs auth failures. It must stay off unless
    asked for explicitly."""
    seen = {}
    monkeypatch.setattr("app.main.fetch_all",
                        lambda t: seen.update(t) or [])
    client.post("/ingest")
    assert seen.get("adzuna_queries") == [], "default ingest must not spend the allowance"


def test_adzuna_runs_only_when_explicitly_requested(client, monkeypatch):
    seen = {}
    monkeypatch.setattr("app.main.fetch_all",
                        lambda t: seen.update(t) or [])
    client.post("/ingest?adzuna=true")
    assert seen.get("adzuna_queries"), "explicit request must inject the manual queries"
    assert seen["adzuna_queries"] == seen["adzuna_queries_manual"]
