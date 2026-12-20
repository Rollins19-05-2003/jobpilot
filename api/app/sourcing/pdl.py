"""People Data Labs adapter — free profile depth, deliberately not emails.

PDL's free plan gives 100 person enrichments/month with no credit card, but
masks contact fields (email/phone come back as booleans). That makes it a bad
email source and a very good *personalisation* source: experience history,
tenure, seniority, skills and summary are all present, and those are what turn
a generic opener into a line that could only have been written to that person.

So the division of labour is: Apollo finds people and reveals the address,
PDL deepens the profile the LLM writes from.
"""
import logging

import httpx

from .. import config
from ..db import consume
from .base import PeopleProvider, SourcedPerson, trim_profile

log = logging.getLogger("jobpilot.sourcing.pdl")

ENRICH_URL = "https://api.peopledatalabs.com/v5/person/enrich"

PROFILE_KEYS = (
    "headline", "summary", "job_title", "job_title_role", "job_title_levels",
    "job_company_name", "job_company_industry", "job_start_date",
    "experience", "skills", "education", "location_name", "interests",
)


def _shrink_experience(profile: dict, keep: int = 4) -> dict:
    """PDL experience arrays are long and verbose; the LLM needs the gist."""
    exp = profile.get("experience")
    if isinstance(exp, list):
        slim = []
        for e in exp[:keep]:
            if not isinstance(e, dict):
                continue
            company = (e.get("company") or {}).get("name")
            title = (e.get("title") or {}).get("name")
            slim.append({k: v for k, v in {
                "company": company, "title": title,
                "start": e.get("start_date"), "end": e.get("end_date"),
            }.items() if v})
        profile["experience"] = slim
    skills = profile.get("skills")
    if isinstance(skills, list):
        profile["skills"] = skills[:15]
    edu = profile.get("education")
    if isinstance(edu, list):
        profile["education"] = [
            {"school": (e.get("school") or {}).get("name"),
             "degree": e.get("degrees")}
            for e in edu[:2] if isinstance(e, dict)
        ]
    return profile


class PDLProvider(PeopleProvider):
    name = "pdl"
    enrich_cost = 1

    def available(self) -> bool:
        return bool(config.PDL_API_KEY)

    def enrich(self, person: SourcedPerson, *, session) -> SourcedPerson:
        """Deepen the profile. Never sets email — free tier can't reveal one."""
        if not self.available() or not person.linkedin_url:
            return person
        # Don't spend a lookup if we already have a usable profile.
        if len(person.profile.get("experience") or []) >= 2:
            return person
        if not consume(session, self.name, self.enrich_cost,
                       config.PDL_MONTHLY_LOOKUPS):
            log.warning("pdl monthly lookups exhausted — skipping enrich")
            return person
        try:
            r = httpx.get(
                ENRICH_URL,
                headers={"X-Api-Key": config.PDL_API_KEY},
                params={"profile": person.linkedin_url, "min_likelihood": 6},
                timeout=30,
            )
            if r.status_code == 404:
                log.info("pdl: no match for %s", person.linkedin_url)
                return person
            r.raise_for_status()
            data = (r.json() or {}).get("data") or {}
        except Exception as e:  # noqa: BLE001
            log.warning("pdl enrich failed for %s: %s", person.full_name, e)
            return person
        if not data:
            return person
        enriched = _shrink_experience(trim_profile(data, PROFILE_KEYS, max_chars=5000))
        # PDL wins on profile depth; Apollo keeps ownership of the email.
        person.profile = {**person.profile, **enriched}
        person.headline = person.headline or (data.get("headline") or "")
        person.title = person.title or (data.get("job_title") or "")
        person.location = person.location or (data.get("location_name") or "")
        if not person.first_name:
            person.first_name = data.get("first_name") or ""
            person.last_name = data.get("last_name") or ""
        return person
