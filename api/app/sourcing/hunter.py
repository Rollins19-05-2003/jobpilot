"""Hunter.io adapter — the free tier that actually returns work emails.

Apollo was the original plan and is no longer viable: as of their current
pricing, `mixed_people/api_search` and `people/match` are excluded from the
Free plan and return 403 even with a master key. People Data Labs is free but
obfuscates email, phone and address below Pro, so it can enrich a profile but
cannot give you something to send to. Hunter's free tier includes API access,
50 credits a month, and full addresses.

The cost model is inverted from Apollo's and that shapes this file:

    Apollo   search = free            enrich = 1 credit per person
    Hunter   search = 1 credit PER EMAIL RETURNED    enrich = usually free

So the spending happens in `search()`, which is why `search_is_free` is False
and why the remaining budget is read *before* the call and used to cap how
many results we ask for. Hunter cannot refund, so asking for ten and keeping
three would waste seven credits.

One domain-search also returns the company's email pattern ("{first}.{last}"),
which is stored on every person. That is worth more than it looks: it lets a
name from any other source be turned into a probable address later without
spending anything.
"""
import logging
import re

import httpx

from .. import config
from ..db import consume, usage_this_month
from .base import PeopleProvider, SourcedPerson, trim_profile

log = logging.getLogger("jobpilot.sourcing.hunter")

#: Query-string credentials appear inside httpx's exception text as well as
#: its request log, so silencing the logger is not enough — an Adzuna 401
#: printed the live app_key straight into the error line. Everything that
#: logs an exception from an HTTP call goes through this first.
_SECRET_RE = re.compile(
    r"((?:app_key|app_id|api_key|key|token)=)[^&\s\"']+", re.I)


def _safe(err: object) -> str:
    return _SECRET_RE.sub(r"\1<redacted>", str(err))


DOMAIN_SEARCH_URL = "https://api.hunter.io/v2/domain-search"
EMAIL_FINDER_URL = "https://api.hunter.io/v2/email-finder"

#: Free plan returns at most 10 per domain; asking for more just wastes a call.
MAX_PER_DOMAIN = 10

PROFILE_KEYS = ("position", "seniority", "department", "confidence",
                "linkedin", "twitter", "verification", "company_pattern")

#: Hunter filters by department, which is far cheaper than fetching everyone
#: and filtering client-side. Recruiters live in "hr"; the engineers and
#: managers worth writing to live in "it" and "executive".
PERSONA_DEPARTMENTS = {
    "recruiter": "hr",
    "ta": "hr",
    "eng_manager": "it",
}


def _looks_like_recruiting(titles: list[str]) -> bool:
    joined = " ".join(titles).lower()
    return any(k in joined for k in ("recruit", "talent", "sourcer", "staffing"))


def _to_person(raw: dict, *, organization: str, pattern: str) -> SourcedPerson:
    email = (raw.get("value") or "").strip()
    verification = (raw.get("verification") or {}).get("status") or ""
    confidence = raw.get("confidence") or 0
    # Hunter grades its own guesses. Treat anything it verified, or scored
    # highly, as usable; the rest is flagged so the UI can warn before a send.
    if email and (verification == "valid" or confidence >= 80):
        status = "verified"
    elif email:
        status = "guessed"
    else:
        status = "unavailable"
    enriched = dict(raw)
    enriched["company_pattern"] = pattern
    return SourcedPerson(
        provider="hunter",
        provider_id=email or f"{raw.get('first_name','')}-{raw.get('last_name','')}",
        first_name=(raw.get("first_name") or "").strip(),
        last_name=(raw.get("last_name") or "").strip(),
        title=(raw.get("position") or "").strip(),
        headline=(raw.get("position") or "").strip(),
        linkedin_url=(raw.get("linkedin") or "") or "",
        email=email,
        email_status=status,
        company_name=organization,
        location="",
        profile=trim_profile(enriched, PROFILE_KEYS),
    )


class HunterProvider(PeopleProvider):
    name = "hunter"
    enrich_cost = 1
    search_is_free = False      # billed per email returned — see module docstring

    def available(self) -> bool:
        return bool(config.HUNTER_API_KEY)

    def _remaining(self, session) -> int:
        used = usage_this_month(session, self.name)
        return max(0, config.HUNTER_MONTHLY_LOOKUPS - used)

    def search(self, *, company_name: str, domain: str, titles: list[str],
               limit: int, session) -> list[SourcedPerson]:
        if not self.available():
            return []
        if not (domain or company_name):
            return []

        remaining = self._remaining(session)
        if remaining <= 0:
            log.warning("hunter: monthly budget exhausted (%d/%d) — not searching",
                        usage_this_month(session, self.name),
                        config.HUNTER_MONTHLY_LOOKUPS)
            return []

        ask = max(1, min(limit, remaining, MAX_PER_DOMAIN))
        params = {
            "api_key": config.HUNTER_API_KEY,
            "limit": ask,
            "type": "personal",          # never role addresses like info@
        }
        # Domain is far more precise: "Fi" or "Zeta" resolve to the wrong
        # company by name, and a wrong domain means wasted credits.
        if domain:
            params["domain"] = domain
        else:
            params["company"] = company_name
        department = PERSONA_DEPARTMENTS["recruiter" if _looks_like_recruiting(titles)
                                         else "eng_manager"]
        params["department"] = department

        try:
            r = httpx.get(DOMAIN_SEARCH_URL, params=params, timeout=30)
            if r.status_code == 401:
                log.error("hunter: key rejected (401) — check HUNTER_API_KEY")
                return []
            if r.status_code == 429:
                log.warning("hunter: rate limited or out of credits (429)")
                return []
            r.raise_for_status()
            data = (r.json() or {}).get("data") or {}
        except Exception as e:  # noqa: BLE001 — a dead provider must not kill sourcing
            log.warning("hunter search failed for %s: %s", domain or company_name, _safe(e))
            return []

        organization = data.get("organization") or company_name
        pattern = data.get("pattern") or ""
        rows = data.get("emails") or []
        people = [_to_person(raw, organization=organization, pattern=pattern)
                  for raw in rows]
        people = [p for p in people if p.first_name and p.has_email]

        # Charge for what actually came back, not what we asked for. Hunter
        # bills per email returned, and a domain with three employees costs
        # three whatever the limit said.
        if people:
            consume(session, self.name, len(people), config.HUNTER_MONTHLY_LOOKUPS)
        log.info("hunter: %d people for %s (dept=%s, %d credits, %d left)",
                 len(people), domain or company_name, department, len(people),
                 self._remaining(session))
        return people

    def enrich(self, person: SourcedPerson, *, session) -> SourcedPerson:
        """Find one specific person's address when search didn't surface them.

        Costs a credit, so it only runs when there is genuinely no email and
        we have enough to identify them. Most Hunter-sourced people arrive
        with an address already and fall straight through.
        """
        if not self.available() or person.has_email:
            return person
        company = person.company_name
        if not (person.first_name and person.last_name and company):
            return person
        if not consume(session, self.name, self.enrich_cost,
                       config.HUNTER_MONTHLY_LOOKUPS):
            log.warning("hunter: monthly budget exhausted — skipping enrich")
            return person
        try:
            r = httpx.get(EMAIL_FINDER_URL, params={
                "api_key": config.HUNTER_API_KEY,
                "company": company,
                "first_name": person.first_name,
                "last_name": person.last_name,
            }, timeout=30)
            r.raise_for_status()
            data = (r.json() or {}).get("data") or {}
        except Exception as e:  # noqa: BLE001
            log.warning("hunter enrich failed for %s: %s", person.full_name, _safe(e))
            return person
        email = (data.get("email") or "").strip()
        if not email:
            return person
        person.email = email
        person.email_status = "verified" if (data.get("score") or 0) >= 80 else "guessed"
        return person
