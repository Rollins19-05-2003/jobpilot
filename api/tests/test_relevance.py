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
