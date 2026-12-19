"""Autopilot: opening -> humans -> grounded hook -> drafted email -> queue.

This is the chain the whole platform exists to run. For one scored job it:

  1. resolves the company (creating a lightweight row if the job came from a
     board that isn't in the curated 50),
  2. searches the sourcing providers for recruiters / TA / engineering
     managers there — free, no credits spent,
  3. ranks them against this specific opening and keeps the top N,
  4. enriches only those N, which is the only step that costs credits,
  5. asks the LLM for a hook grounded in their actual profile,
  6. drafts an opening-specific email,
  7. queues it.

It stops at the queue on purpose. Nothing is sent until a human approves it,
and the send path enforces a daily cap independently of this code.

Every step degrades instead of raising: no providers configured, no email
found, no grounded hook — each produces a skip with a reason in the result,
because a half-finished run that tells you why is far more useful than a 500.
"""
import logging
import re
from urllib.parse import urlparse

from .. import config
from ..db import (Company, Contact, Job, OutreachDraft, STATUSES)
from ..sourcing import registry
from ..sourcing.base import SourcedPerson
from . import drafter, hooks

log = logging.getLogger("jobpilot.autopilot")

# Hosts that are an ATS, not the employer — parsing a domain out of these
# would send Apollo looking for people who work at Greenhouse.
ATS_HOSTS = {
    "boards.greenhouse.io", "job-boards.greenhouse.io", "jobs.lever.co",
    "jobs.ashbyhq.com", "apply.workable.com", "jobs.smartrecruiters.com",
    "linkedin.com", "www.linkedin.com", "indeed.com", "www.indeed.com",
    "naukri.com", "www.naukri.com", "greenhouse.io", "lever.co",
    "ashbyhq.com", "workable.com", "smartrecruiters.com",
}


def domain_for(company: Company) -> str:
    """Best-effort employer domain. Empty string is an acceptable answer."""
    if company.domain:
        return company.domain.strip().lower()
    for url in (company.careers_url or "", company.linkedin_people_url or ""):
        if not url:
            continue
        host = (urlparse(url if "://" in url else f"https://{url}").hostname or "").lower()
        host = host[4:] if host.startswith("www.") else host
        if host and host not in ATS_HOSTS and not host.endswith(".greenhouse.io"):
            return host
    return ""


def resolve_company(session, job: Job) -> Company:
    """Find the Company for a job, or create a minimal row for it.

    Jobs carry a company *name* from whichever board they came from; the
    curated list carries 50 hand-written rows. Most openings will match one.
    The rest still deserve outreach, so they get a stub rather than a skip.
    """
    name = (job.company or "").strip()
    company = session.query(Company).filter(Company.name.ilike(name)).first()
    if company:
        return company
    company = Company(
        name=name, tier=None, tier_label="", hq_location=job.location or "",
        why_target=f"Hiring for {job.title}", careers_url=job.url or "",
        priority="med", status="researching",
        notes="auto-created by autopilot from a job posting",
    )
    session.add(company)
    session.flush()
    log.info("autopilot created company row for %s", name)
    return company


def _existing_contact(session, company_id: int, person: SourcedPerson) -> Contact | None:
    q = session.query(Contact).filter(Contact.company_id == company_id)
    if person.provider_id:
        hit = q.filter(Contact.provider_person_id == person.provider_id).first()
        if hit:
            return hit
    if person.linkedin_url:
        hit = q.filter(Contact.linkedin_url == person.linkedin_url).first()
        if hit:
            return hit
    return (q.filter(Contact.first_name.ilike(person.first_name),
                     Contact.last_name.ilike(person.last_name or ""))
             .first() if person.first_name else None)


def _already_queued(session, contact_id: int, job_id: int) -> bool:
    return session.query(OutreachDraft).filter(
        OutreachDraft.contact_id == contact_id,
        OutreachDraft.job_id == job_id,
        OutreachDraft.status.in_(["draft", "queued", "approved", "sent"]),
    ).first() is not None


def run_for_job(session, job: Job, *, max_contacts: int | None = None,
                require_email: bool = True) -> dict:
    """Source, personalise and queue outreach for one opening."""
    max_contacts = max_contacts or config.SOURCING_MAX_PER_COMPANY
    result: dict = {
        "job_id": job.id, "job_title": job.title, "company": job.company,
        "found": 0, "queued": 0, "contacts": [], "skipped": [],
    }

    if not registry.available_providers():
        result["skipped"].append({"reason": "no sourcing provider configured — set APOLLO_API_KEY"})
        return result

    company = resolve_company(session, job)
    domain = domain_for(company)
    people = registry.search_people(
        company_name=company.name, domain=domain,
        job_title=job.title or "", limit=max_contacts, session=session,
    )
    result["found"] = len(people)
    if not people:
        result["skipped"].append({"reason": f"no people found at {company.name}"})
        return result

    profile = config.load_profile()
    company_dict = company.as_dict()
    job_dict = job.as_dict() | {"jd_text": job.jd_text or ""}

    for person in people:
        label = person.full_name or "(unnamed)"

        # Spend credits only here, and only for people we intend to write to.
        person = registry.enrich_person(person, session=session)
        if require_email and not person.has_email:
            result["skipped"].append({"person": label, "reason": "no email available"})
            continue

        contact = _existing_contact(session, company.id, person)
        if contact is None:
            contact = Contact(
                company_id=company.id,
                first_name=person.first_name, last_name=person.last_name,
                role_title=person.title, linkedin_url=person.linkedin_url,
                email=person.email,
                email_source=person.provider if person.has_email else "manual",
                email_verified=(person.email_status == "verified"),
                persona=person.persona, headline=person.headline,
                profile_json=person.profile, sourced_from=person.provider,
                provider_person_id=person.provider_id,
            )
            session.add(contact)
            session.flush()
        else:
            # Refresh what we learned without clobbering anything manual.
            contact.email = contact.email or person.email
            contact.headline = contact.headline or person.headline
            contact.profile_json = contact.profile_json or person.profile
            contact.linkedin_url = contact.linkedin_url or person.linkedin_url

        if _already_queued(session, contact.id, job.id):
            result["skipped"].append({"person": label, "reason": "already queued for this opening"})
            continue

        contact_dict = contact.as_dict() | {"profile": contact.profile_json or {}}

        # --- the hook: grounded, or we don't write at all ---
        if not (contact.hook or "").strip():
            generated = hooks.generate_hook(profile, contact_dict, company_dict, job_dict)
            if generated is None:
                result["skipped"].append(
                    {"person": label, "reason": "no grounded hook — profile too thin"})
                continue
            contact.hook = generated["hook"]
            contact.hook_auto = True
            contact.notes = ((contact.notes or "") +
                             f"\nhook basis: {generated['basis']}").strip()
            contact_dict["hook"] = contact.hook

        written = drafter.draft(profile, contact_dict, company_dict,
                                version="opening", job=job_dict)
        if written is None:
            result["skipped"].append({"person": label, "reason": "drafting failed"})
            continue

        row = OutreachDraft(
            contact_id=contact.id, template_version="opening",
            subject=written["subject"], body=written["body"],
            status="queued", job_id=job.id, to_email=contact.email or "",
        )
        session.add(row)
        if contact.status == "identified":
            contact.status = "drafted"
        if company.status in ("not_started", "researching"):
            company.status = "outreaching"
        session.flush()

        result["queued"] += 1
        result["contacts"].append({
            "contact_id": contact.id, "draft_id": row.id, "name": label,
            "title": person.title, "persona": person.persona,
            "email": contact.email, "hook": contact.hook,
            "hook_auto": bool(contact.hook_auto), "subject": row.subject,
        })

    return result


def run_daily(session, *, min_score: int | None = None, max_jobs: int = 3,
              max_contacts: int | None = None) -> dict:
    """Autopilot across today's best unworked openings.

    Capped hard: free LLM and provider tiers are the binding constraint, and
    so is the ten-sends-a-day rail downstream. Three jobs x three contacts is
    already more than a human can personally follow up on.
    """
    min_score = config.STRONG_FIT if min_score is None else min_score
    jobs = (session.query(Job)
            .filter(Job.fit_score.isnot(None), Job.fit_score >= min_score,
                    Job.status.in_(["found", "shortlisted"]))
            .order_by(Job.fit_score.desc())
            .limit(max_jobs * 3).all())

    runs, used = [], 0
    for job in jobs:
        if used >= max_jobs:
            break
        # Skip openings already fully worked, without burning a provider call.
        if session.query(OutreachDraft).filter(OutreachDraft.job_id == job.id).first():
            continue
        runs.append(run_for_job(session, job, max_contacts=max_contacts))
        used += 1

    return {
        "jobs_processed": len(runs),
        "queued_total": sum(r["queued"] for r in runs),
        "runs": runs,
    }
