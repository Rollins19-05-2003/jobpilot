"""Ingestion from free, public ATS APIs (no keys, no scraping, no ToS drama).

Greenhouse:      https://boards-api.greenhouse.io/v1/boards/<slug>/jobs?content=true
Lever:           https://api.lever.co/v0/postings/<slug>?mode=json
Ashby:           https://api.ashbyhq.com/posting-api/job-board/<slug>
SmartRecruiters: https://api.smartrecruiters.com/v1/companies/<slug>/postings
Workable:        https://apply.workable.com/api/v1/widget/accounts/<slug>?details=true

Plus two keyed aggregators, both free tier and both official APIs rather than
scrapers:
  JSearch (RapidAPI, ~200 req/month) — Google-for-Jobs, which is how LinkedIn
    and Indeed postings reach this pipeline.
  Adzuna  (adzuna.in, ~250 calls/day) — India-native aggregator; this is the
    route to Naukri listings. Neither LinkedIn nor Naukri has a public jobs
    API of its own, so an aggregator is the only non-scraping option.

Every adapter emits the same shape:
    {source, company, title, location, url, jd_text, posted_at}
`posted_at` is the employer's own publication date, not the time we noticed
the job — without it "recent" would just mean "recently crawled", and a
six-month-old listing would look fresh on its first crawl.
"""
import html
import logging
import os
import re
from datetime import datetime, timedelta, timezone

import httpx

from .. import config

log = logging.getLogger("jobpilot.ingest")

#: Query-string credentials appear inside httpx's exception text as well as
#: its request log, so silencing the logger is not enough — an Adzuna 401
#: printed the live app_key straight into the error line. Everything that
#: logs an exception from an HTTP call goes through this first.
_SECRET_RE = re.compile(
    r"((?:app_key|app_id|api_key|key|token)=)[^&\s\"']+", re.I)


def _safe(err: object) -> str:
    return _SECRET_RE.sub(r"\1<redacted>", str(err))


GREENHOUSE_URL = "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
LEVER_URL = "https://api.lever.co/v0/postings/{slug}?mode=json"
ASHBY_URL = "https://api.ashbyhq.com/posting-api/job-board/{slug}"
SMARTRECRUITERS_URL = "https://api.smartrecruiters.com/v1/companies/{slug}/postings"
SMARTRECRUITERS_DETAIL_URL = "https://api.smartrecruiters.com/v1/companies/{slug}/postings/{post_id}"
WORKABLE_URL = "https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true"
# RapidAPI removed GET /search; /search-v2 is the live endpoint and it
# returns a different envelope ({"data": {"jobs": [...]}} rather than
# {"data": [...]}). Overridable so a future rename is one env var.
JSEARCH_URL = os.getenv("JSEARCH_URL",
                        "https://jsearch.p.rapidapi.com/search-v2")
ADZUNA_URL = "https://api.adzuna.com/v1/api/jobs/in/search/1"

TAG_RE = re.compile(r"<[^>]+>")


def _clean(raw_html: str) -> str:
    """Strip HTML tags/entities from a JD so we feed clean text to the LLM."""
    text = html.unescape(raw_html or "")
    text = TAG_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def _parse_date(value) -> datetime | None:
    """Normalise the half-dozen date formats the boards use into aware UTC.

    Lever sends epoch milliseconds, everyone else sends ISO-8601 with or
    without a zone. A date we cannot parse becomes None, which the freshness
    gate treats as "unknown" rather than "stale" — dropping a job because its
    timestamp was in an odd format would be the wrong failure.
    """
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(float(value) / 1000, tz=timezone.utc)
        text = str(value).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, OSError, OverflowError, TypeError):
        return None


def _is_fresh(posted_at: datetime | None, max_age_days: int) -> bool:
    if posted_at is None or max_age_days <= 0:
        return True
    return posted_at >= datetime.now(timezone.utc) - timedelta(days=max_age_days)


def _location_ok(location: str, targets: dict) -> bool:
    """The bare word "remote" is the trap here.

    At a US company "Remote" means "remote *within the US*", and matching it
    naively flooded the funnel with roles that will never hire out of
    Bangalore — measured at 454 matches of which only 222 were reachable.

    A blocklist of foreign region names leaks: "Remote US", "Remote - Estonia"
    and "Remote, AMER" all slid past a 48-entry one. So the test is inverted.
    A remote posting passes only if, after removing the word "remote" and
    punctuation, nothing is left (genuinely unscoped) or what is left is an
    explicitly global token. Any other qualifier is a region, and a region
    that is not India is not somewhere we can be hired.
    """
    text = (location or "").lower().strip()
    india = targets.get("keywords_location") or []
    if not india:
        return True
    if any(k in text for k in india):
        return True            # India named, possibly among other locations
    if not text:
        return True            # unspecified — let the scorer judge it
    if "remote" not in text:
        return False           # a named non-India location
    remainder = re.sub(r"[^a-z]+", " ", text.replace("remote", " ")).strip()
    if not remainder:
        return True            # plain "Remote" — open to anyone
    allowed = set(targets.get("remote_global_tokens") or [])
    return bool(remainder) and all(w in allowed for w in remainder.split())


def _title_ok(title: str, targets: dict) -> bool:
    """Seniority is a hard filter, not a scoring nudge.

    A Staff or Principal opening wants 8-12 years; sending it to the LLM
    burns free-tier quota to be told "no" every single day. Dropping it at
    ingest keeps the scoring budget on roles that can actually be won.
    """
    # Normalise punctuation to spaces first: "Manager, Software Engineering"
    # must match the " manager " token, and it does not without this.
    t = " " + re.sub(r"[^a-z0-9+#]+", " ", title.lower()).strip() + " "
    if any(k in t for k in (targets.get("exclude_title") or [])):
        return False
    keywords = targets.get("keywords_title") or []
    return not keywords or any(k in t for k in keywords)


def _matches(title: str, location: str, targets: dict) -> bool:
    return _title_ok(title, targets) and _location_ok(location, targets)


def _company_name(slug: str, targets: dict) -> str:
    """`slug.title()` turns "scaleai" into "Scaleai"; let targets.json override."""
    return (targets.get("display_names") or {}).get(slug) or slug.replace("-", " ").title()


def fetch_greenhouse(slug: str, targets: dict, client: httpx.Client) -> list[dict]:
    out = []
    try:
        r = client.get(GREENHOUSE_URL.format(slug=slug), timeout=20)
        r.raise_for_status()
        for j in r.json().get("jobs", []):
            title = j.get("title", "")
            location = (j.get("location") or {}).get("name", "")
            if not _matches(title, location, targets):
                continue
            out.append({
                "source": "greenhouse",
                "company": _company_name(slug, targets),
                "title": title,
                "location": location,
                "url": j.get("absolute_url", ""),
                "jd_text": _clean(j.get("content", "")),
                # first_published is when the role opened; updated_at moves
                # whenever anyone edits a typo, so it overstates freshness.
                "posted_at": _parse_date(j.get("first_published") or j.get("updated_at")),
            })
    except Exception as e:  # noqa: BLE001 — one bad board must not kill the run
        log.warning("greenhouse:%s failed: %s", slug, _safe(e))
    return out


def fetch_lever(slug: str, targets: dict, client: httpx.Client) -> list[dict]:
    out = []
    try:
        r = client.get(LEVER_URL.format(slug=slug), timeout=20)
        r.raise_for_status()
        for j in r.json():
            title = j.get("text", "")
            cats = j.get("categories") or {}
            # allLocations catches "Bangalore" on a posting whose primary
            # location field says something else.
            location = ", ".join(dict.fromkeys(
                [cats.get("location") or ""] + list(cats.get("allLocations") or [])
            )).strip(", ")
            if not _matches(title, location, targets):
                continue
            out.append({
                "source": "lever",
                "company": _company_name(slug, targets),
                "title": title,
                "location": location,
                "url": j.get("hostedUrl", ""),
                "jd_text": _clean(j.get("descriptionPlain") or j.get("description", "")),
                "posted_at": _parse_date(j.get("createdAt")),
            })
    except Exception as e:  # noqa: BLE001
        log.warning("lever:%s failed: %s", slug, _safe(e))
    return out


def fetch_ashby(slug: str, targets: dict, client: httpx.Client) -> list[dict]:
    out = []
    try:
        r = client.get(ASHBY_URL.format(slug=slug), timeout=20)
        r.raise_for_status()
        for j in r.json().get("jobs", []):
            title = j.get("title", "")
            secondary = [s.get("location", "") if isinstance(s, dict) else str(s)
                         for s in (j.get("secondaryLocations") or [])]
            location = ", ".join(x for x in [j.get("location") or ""] + secondary if x)
            if not _matches(title, location, targets):
                continue
            out.append({
                "source": "ashby",
                "company": _company_name(slug, targets),
                "title": title,
                "location": location,
                "url": j.get("jobUrl") or j.get("applyUrl", ""),
                "jd_text": _clean(j.get("descriptionHtml", "")),
                "posted_at": _parse_date(j.get("publishedAt")),
            })
    except Exception as e:  # noqa: BLE001
        log.warning("ashby:%s failed: %s", slug, _safe(e))
    return out


def fetch_smartrecruiters(slug: str, targets: dict, client: httpx.Client) -> list[dict]:
    """List postings, then fetch full JDs only for title/location matches —
    the list endpoint has no description, and per-posting calls add up."""
    out = []
    try:
        # The list endpoint caps at 100 and Swiggy/Freshworks/Bluestone each
        # carry more than that, so page until the tail. Capped at 400 so one
        # enormous board can't dominate the run.
        postings = []
        for offset in range(0, 400, 100):
            page = client.get(SMARTRECRUITERS_URL.format(slug=slug),
                              params={"limit": 100, "offset": offset}, timeout=20)
            page.raise_for_status()
            batch = page.json().get("content", [])
            postings.extend(batch)
            if len(batch) < 100:
                break
        for j in postings:
            title = j.get("name", "")
            loc = j.get("location") or {}
            location = ", ".join(x for x in (loc.get("city"), loc.get("country")) if x)
            if not _matches(title, location, targets):
                continue
            jd_text = ""
            try:
                detail = client.get(
                    SMARTRECRUITERS_DETAIL_URL.format(slug=slug, post_id=j.get("id")), timeout=20
                )
                detail.raise_for_status()
                sections = (detail.json().get("jobAd") or {}).get("sections") or {}
                jd_text = _clean(" ".join(s.get("text", "") for s in sections.values() if isinstance(s, dict)))
            except Exception as e:  # noqa: BLE001 — a missing JD is fine, the job still counts
                log.warning("smartrecruiters:%s detail %s failed: %s", slug, j.get("id"), e)
            out.append({
                "source": "smartrecruiters",
                "company": j.get("company", {}).get("name") or _company_name(slug, targets),
                "title": title,
                "location": location,
                "url": f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}",
                "jd_text": jd_text,
                "posted_at": _parse_date(j.get("releasedDate") or j.get("createdOn")),
            })
    except Exception as e:  # noqa: BLE001
        log.warning("smartrecruiters:%s failed: %s", slug, _safe(e))
    return out


def fetch_workable(slug: str, targets: dict, client: httpx.Client) -> list[dict]:
    out = []
    try:
        r = client.get(WORKABLE_URL.format(slug=slug), timeout=20)
        r.raise_for_status()
        for j in r.json().get("jobs", []):
            title = j.get("title", "")
            location = ", ".join(x for x in (j.get("city"), j.get("country")) if x)
            if not _matches(title, location, targets):
                continue
            out.append({
                "source": "workable",
                "company": _company_name(slug, targets),
                "title": title,
                "location": location,
                "url": j.get("url", ""),
                "jd_text": _clean(j.get("description", "")),
                "posted_at": _parse_date(j.get("published_on") or j.get("created_at")),
            })
    except Exception as e:  # noqa: BLE001
        log.warning("workable:%s failed: %s", slug, _safe(e))
    return out


def fetch_jsearch(query: str, targets: dict, client: httpx.Client) -> list[dict]:
    """Google-for-Jobs via JSearch (RapidAPI). Surfaces LinkedIn/Indeed/Naukri
    postings through an official API instead of scraping. Free tier is ~200
    requests/month — one page per query per day keeps us safely inside it."""
    out = []
    if not config.RAPIDAPI_KEY:
        return out
    try:
        r = client.get(
            JSEARCH_URL,
            params={"query": query, "page": 1, "num_pages": 1,
                    "date_posted": "week", "country": "in"},
            headers={
                "X-RapidAPI-Key": config.RAPIDAPI_KEY,
                "X-RapidAPI-Host": "jsearch.p.rapidapi.com",
            },
            timeout=30,
        )
        if r.status_code == 403:
            log.error("jsearch: 403 — key not subscribed to this API on RapidAPI")
            return out
        if r.status_code == 404:
            log.error("jsearch: 404 on %s — endpoint moved again; set JSEARCH_URL",
                      JSEARCH_URL)
            return out
        r.raise_for_status()
        payload = (r.json() or {}).get("data")
        # v2 wraps the list; the old endpoint returned it bare. Accept both so
        # an endpoint rollback doesn't silently yield zero jobs.
        rows = payload.get("jobs", []) if isinstance(payload, dict) else (payload or [])
        for j in rows:
            title = j.get("job_title", "")
            # job_location is already "Bengaluru, Karnataka"; the city+country
            # concat produced "Bengaluru, IN", which reads worse and loses state.
            location = j.get("job_location") or ", ".join(
                x for x in (j.get("job_city"), j.get("job_country")) if x)
            if j.get("job_is_remote") and "remote" not in location.lower():
                location = f"{location}, Remote".strip(", ")
            if not _matches(title, location, targets):
                continue
            out.append({
                "source": "jsearch",
                "company": j.get("employer_name", "") or "Unknown",
                "title": title,
                "location": location,
                "url": j.get("job_apply_link", ""),
                "jd_text": _clean(j.get("job_description", "")),
                "posted_at": _parse_date(j.get("job_posted_at_datetime_utc")),
            })
    except Exception as e:  # noqa: BLE001
        log.warning("jsearch:%r failed: %s", query, _safe(e))
    return out


def fetch_adzuna(query: str, targets: dict, client: httpx.Client) -> list[dict]:
    """Adzuna's India index (/jobs/in/) — the practical route to Naukri and
    the Indian job boards, which have no public APIs of their own. Free tier
    is generous (~250 calls/day) but descriptions come back truncated to a
    couple of hundred characters, so these rows score on title and snippet."""
    out = []
    if not (config.ADZUNA_APP_ID and config.ADZUNA_APP_KEY):
        return out
    try:
        r = client.get(
            ADZUNA_URL,
            params={
                "app_id": config.ADZUNA_APP_ID,
                "app_key": config.ADZUNA_APP_KEY,
                "what": query,
                "results_per_page": 50,
                "max_days_old": max(config.MAX_JOB_AGE_DAYS, 1),
                "content-type": "application/json",
            },
            timeout=30,
        )
        r.raise_for_status()
        for j in r.json().get("results", []):
            title = j.get("title", "") or ""
            location = (j.get("location") or {}).get("display_name", "") or ""
            if not _matches(_clean(title), location, targets):
                continue
            out.append({
                "source": "adzuna",
                "company": (j.get("company") or {}).get("display_name") or "Unknown",
                "title": _clean(title),
                "location": location,
                "url": j.get("redirect_url", ""),
                "jd_text": _clean(j.get("description", "")),
                "posted_at": _parse_date(j.get("created")),
            })
    except Exception as e:  # noqa: BLE001
        log.warning("adzuna:%r failed: %s", query, _safe(e))
    return out


def fetch_all(targets: dict) -> list[dict]:
    jobs: list[dict] = []
    with httpx.Client(headers={"User-Agent": "JobPilot/0.3"}) as client:
        for slug in targets.get("greenhouse", []):
            jobs.extend(fetch_greenhouse(slug, targets, client))
        for slug in targets.get("lever", []):
            jobs.extend(fetch_lever(slug, targets, client))
        for slug in targets.get("ashby", []):
            jobs.extend(fetch_ashby(slug, targets, client))
        for slug in targets.get("smartrecruiters", []):
            jobs.extend(fetch_smartrecruiters(slug, targets, client))
        for slug in targets.get("workable", []):
            jobs.extend(fetch_workable(slug, targets, client))
        for query in targets.get("jsearch_queries", []):
            jobs.extend(fetch_jsearch(query, targets, client))
        for query in targets.get("adzuna_queries", []):
            jobs.extend(fetch_adzuna(query, targets, client))

    max_age = int(targets.get("max_age_days", config.MAX_JOB_AGE_DAYS))
    fresh = [j for j in jobs if _is_fresh(j.get("posted_at"), max_age)]
    dropped = len(jobs) - len(fresh)
    if dropped:
        log.info("dropped %d job(s) older than %d days", dropped, max_age)
    # Newest first, undated last: the digest and the dashboard both read the
    # head of this list, so ordering here is what makes "recent" mean anything.
    fresh.sort(key=lambda j: j.get("posted_at") or datetime.min.replace(tzinfo=timezone.utc),
               reverse=True)
    log.info("fetched %d matching jobs (%d fresh within %dd)", len(jobs), len(fresh), max_age)
    return fresh
