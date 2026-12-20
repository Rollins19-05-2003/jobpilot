"""Provider registry + relevance ranking.

Search uses the first provider that can do it; enrichment runs through every
available provider in order, because they contribute different things (Apollo
the email, PDL the depth). All of it degrades to an empty list rather than an
exception, so the dashboard shows "no providers configured" instead of a 500.
"""
import logging
import re

from .. import config
from ..db import ProviderUsage, usage_this_month
from .apollo import ApolloProvider
from .hunter import HunterProvider
from .base import SourcedPerson, is_worth_contacting
from .pdl import PDLProvider

log = logging.getLogger("jobpilot.sourcing")

# Order matters: search takes the first available, enrich runs them all.
PROVIDERS = [HunterProvider(), ApolloProvider(), PDLProvider()]

BUDGETS = {
    "hunter": lambda: config.HUNTER_MONTHLY_LOOKUPS,
    "apollo": lambda: config.APOLLO_MONTHLY_CREDITS,
    "pdl": lambda: config.PDL_MONTHLY_LOOKUPS,
    "hunter": lambda: config.HUNTER_MONTHLY_LOOKUPS,
}

STOPWORDS = {
    "senior", "staff", "principal", "lead", "junior", "the", "and", "of",
    "engineer", "engineering", "developer", "i", "ii", "iii", "sr", "jr",
}


def available_providers() -> list:
    return [p for p in PROVIDERS if p.available()]


def provider_status(session) -> dict:
    """What's configured and how much free tier is left this month."""
    out = []
    for p in PROVIDERS:
        budget = BUDGETS.get(p.name, lambda: 0)()
        used = usage_this_month(session, p.name)
        out.append({
            "provider": p.name,
            "configured": p.available(),
            "monthly_budget": budget,
            "used_this_month": used,
            "remaining": max(0, budget - used),
        })
    return {"providers": out, "any_configured": bool(available_providers())}


def remaining_budget(session) -> dict[str, int]:
    """Credits left this month, per configured provider."""
    return {p["provider"]: p["remaining"]
            for p in provider_status(session)["providers"] if p["configured"]}


def any_budget_left(session) -> bool:
    """False when every configured provider is out of credits.

    A bulk run checks this between jobs so it stops once rather than logging
    the same exhaustion error for every remaining opening.
    """
    budgets = remaining_budget(session)
    if not budgets:
        return False
    # A provider whose search is free (Apollo-style) can always still run.
    for p in PROVIDERS:
        if p.available() and p.search_is_free:
            return True
    return any(v > 0 for v in budgets.values())


def titles_for(personas: list[str]) -> list[str]:
    titles: list[str] = []
    for persona in personas:
        titles.extend(config.SOURCING_TITLES.get(persona, []))
    return list(dict.fromkeys(titles))  # de-dupe, keep order


def _tokens(text: str) -> set[str]:
    return {w for w in re.split(r"[^a-z0-9+#]+", (text or "").lower())
            if w and w not in STOPWORDS and len(w) > 1}


def relevance(person: SourcedPerson, job_title: str = "") -> float:
    """Rank candidates for a specific opening. Higher is better.

    Deliberately simple and explainable — no embeddings. An interviewer can
    read this and agree or disagree with it, which is the point.
    """
    score = 0.0
    persona = person.persona
    # Recruiters and TA are the reliable door; managers are the higher-value
    # but lower-probability door. Both beat a random engineer.
    score += {"recruiter": 3.0, "ta": 3.0, "eng_manager": 4.0}.get(persona, 1.0)
    if job_title:
        overlap = _tokens(person.title) & _tokens(job_title)
        score += 2.0 * len(overlap)
    if person.has_email:
        score += 2.5          # a person we can't reach is worth little
    if person.linkedin_url:
        score += 0.5
    if person.profile.get("experience"):
        score += 0.5          # enough depth to personalise
    return score


def search_people(*, company_name: str, domain: str = "",
                  personas: list[str] | None = None,
                  job_title: str = "", limit: int = 3, session) -> list[SourcedPerson]:
    """Find humans at a company, ranked for this opening.

    Free providers are over-fetched (limit * 4) so `relevance` has a real pool
    to rank; a provider that bills per result is asked for exactly what we
    need, because over-fetching it would spend four credits to discard three.
    """
    personas = personas or ["recruiter", "ta", "eng_manager"]
    titles = titles_for(personas)
    for provider in PROVIDERS:
        if not provider.available():
            continue
        ask = limit * 4 if provider.search_is_free else limit
        found = provider.search(company_name=company_name, domain=domain,
                                titles=titles, limit=ask, session=session)
        # Hunter returns whoever it has for a domain, which at a large
        # company is mostly comms, marketing and sales. A live SAP search
        # surfaced two Communications directors and drafted both of them an
        # email about a Java backend role. Returning nobody is the better
        # outcome: a misdirected cold email burns the one impression you get.
        on_target = [p for p in found if is_worth_contacting(p.title or p.headline)]
        dropped = len(found) - len(on_target)
        if dropped:
            log.info("dropped %d off-target contact(s) at %s: %s", dropped,
                     company_name or domain,
                     ", ".join(f"{p.full_name} ({p.title})"
                               for p in found if p not in on_target))
        if on_target:
            on_target.sort(key=lambda p: relevance(p, job_title), reverse=True)
            return on_target[:limit]
    if not available_providers():
        log.warning("no sourcing providers configured — set HUNTER_API_KEY")
    return []


def enrich_person(person: SourcedPerson, *, session) -> SourcedPerson:
    """Run every available provider over one person. Charges budgets."""
    for provider in PROVIDERS:
        if provider.available():
            person = provider.enrich(person, session=session)
    return person
