"""Apollo.io adapter — the primary free-tier people source.

Free plan economics, which is the whole reason this is provider #1:
  * POST /mixed_people/api_search  costs 0 credits but returns no emails
  * POST /people/match             costs 1-9 credits and does return an email
  * 75 credits/month, 50 req/min, 600 req/day

So: search wide for free, then spend a credit only on the two or three humans
you actually intend to write to. The budget ledger in db.consume() enforces
that locally, because discovering the limit via a 402 mid-run is worse.
"""
import logging

import httpx

from .. import config
from ..db import consume
from .base import PeopleProvider, SourcedPerson, trim_profile

log = logging.getLogger("jobpilot.sourcing.apollo")

SEARCH_URL = "https://api.apollo.io/api/v1/mixed_people/api_search"
MATCH_URL = "https://api.apollo.io/api/v1/people/match"

PROFILE_KEYS = (
    "headline", "title", "seniority", "departments", "subdepartments",
    "functions", "employment_history", "city", "state", "country",
)


def _org_name(person: dict) -> str:
    org = person.get("organization") or {}
    return org.get("name") or person.get("organization_name") or ""


def _to_person(raw: dict) -> SourcedPerson:
    """Apollo person JSON -> SourcedPerson. Defensive: every field optional."""
    email = (raw.get("email") or "").strip()
    # Apollo returns this literal placeholder when the plan can't reveal it.
    if email in {"email_not_unlocked@domain.com", "null"}:
        email = ""
    status = raw.get("email_status") or ""
    return SourcedPerson(
        provider="apollo",
        provider_id=str(raw.get("id") or ""),
        first_name=(raw.get("first_name") or "").strip(),
        last_name=(raw.get("last_name") or "").strip(),
        title=(raw.get("title") or "").strip(),
        headline=(raw.get("headline") or "").strip(),
        linkedin_url=(raw.get("linkedin_url") or "").strip(),
        email=email,
        email_status=("verified" if status == "verified"
                      else "guessed" if email else "unavailable"),
        company_name=_org_name(raw),
        location=", ".join(x for x in (raw.get("city"), raw.get("country")) if x),
        profile=trim_profile(raw, PROFILE_KEYS),
    )


class ApolloProvider(PeopleProvider):
    name = "apollo"
    enrich_cost = 1

    def available(self) -> bool:
        return bool(config.APOLLO_API_KEY)

    def _headers(self) -> dict:
        # Apollo dropped query/body key auth in Sept 2024 — header only.
        return {
            "x-api-key": config.APOLLO_API_KEY,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def search(self, *, company_name: str, domain: str, titles: list[str],
               limit: int, session) -> list[SourcedPerson]:
        if not self.available():
            return []
        body: dict = {"page": 1, "per_page": max(1, min(limit * 3, 25))}
        if titles:
            body["person_titles"] = titles
        # Domain is far more precise than name — Apollo resolves "Google" to
        # dozens of unrelated orgs. Fall back to the name only if we must.
        if domain:
            body["q_organization_domains"] = [domain]
        elif company_name:
            body["q_organization_name"] = company_name
        else:
            return []
        try:
            r = httpx.post(SEARCH_URL, headers=self._headers(), json=body, timeout=30)
            r.raise_for_status()
            data = r.json()
        except Exception as e:  # noqa: BLE001 — a dead provider must not kill sourcing
            log.warning("apollo search failed for %s: %s", company_name or domain, e)
            return []
        # Apollo splits results across these two keys depending on plan//endpoint.
        rows = (data.get("people") or []) + (data.get("contacts") or [])
        people = [_to_person(p) for p in rows]
        # Drop obvious junk before the caller spends credits on anyone.
        people = [p for p in people if p.first_name and p.title]
        log.info("apollo: %d people for %s", len(people), company_name or domain)
        return people[:limit]

    def enrich(self, person: SourcedPerson, *, session) -> SourcedPerson:
        """Spend one credit to reveal a work email. No-op if already known."""
        if not self.available() or person.has_email:
            return person
        if not consume(session, self.name, self.enrich_cost,
                       config.APOLLO_MONTHLY_CREDITS):
            log.warning("apollo monthly credits exhausted — skipping enrich")
            return person
        params: dict = {"reveal_personal_emails": "false",
                        "reveal_phone_number": "false"}
        if person.linkedin_url:
            params["linkedin_url"] = person.linkedin_url
        else:
            params.update({"first_name": person.first_name,
                           "last_name": person.last_name})
            if person.company_name:
                params["organization_name"] = person.company_name
        try:
            r = httpx.post(MATCH_URL, headers=self._headers(), params=params, timeout=30)
            r.raise_for_status()
            matched = (r.json() or {}).get("person") or {}
        except Exception as e:  # noqa: BLE001
            log.warning("apollo enrich failed for %s: %s", person.full_name, e)
            return person
        if not matched:
            return person
        fresh = _to_person(matched)
        # Merge rather than replace: search results sometimes carry fields the
        # match response omits.
        person.email = fresh.email or person.email
        person.email_status = fresh.email_status if fresh.email else person.email_status
        person.title = person.title or fresh.title
        person.headline = person.headline or fresh.headline
        person.linkedin_url = person.linkedin_url or fresh.linkedin_url
        person.provider_id = person.provider_id or fresh.provider_id
        person.profile = {**fresh.profile, **person.profile}
        return person
