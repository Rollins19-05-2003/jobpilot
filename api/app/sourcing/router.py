"""Sourcing + autopilot endpoints.

Split by cost, because that's the distinction that matters when every
provider is on a free tier:

  /sourcing/providers   free     what's configured, what budget is left
  /sourcing/search      free     who works there (Apollo search = 0 credits)
  /sourcing/import      COSTS    enrich one person and save them as a contact
  /autopilot/job/{id}   COSTS    the full chain for one opening
  /autopilot/daily      COSTS    the full chain across today's best openings

Nothing here sends anything. The chain always stops at a queued draft.
"""
import logging

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from .. import config
from ..db import Company, Contact, Job, SessionLocal
from ..outreach import autopilot
from . import registry
from .base import SourcedPerson

log = logging.getLogger("jobpilot.sourcing.router")

router = APIRouter(tags=["sourcing"])


@router.get("/sourcing/providers")
def providers() -> dict:
    """Which providers are live and how much free tier is left this month."""
    with SessionLocal() as s:
        return registry.provider_status(s)


@router.get("/sourcing/search")
def search(
    company: str | None = Query(default=None, description="company name"),
    company_id: int | None = Query(default=None),
    job_id: int | None = Query(default=None, description="rank results for this opening"),
    limit: int = Query(default=5, ge=1, le=25),
) -> dict:
    """Find humans at a company. Costs no credits — emails are not revealed."""
    with SessionLocal() as s:
        row = None
        if company_id:
            row = s.get(Company, company_id)
        elif company:
            row = s.query(Company).filter(Company.name.ilike(company)).first()
        if row is None and not company:
            raise HTTPException(400, "pass company or company_id")

        job = s.get(Job, job_id) if job_id else None
        name = row.name if row else company
        domain = autopilot.domain_for(row) if row else ""
        people = registry.search_people(
            company_name=name, domain=domain,
            job_title=(job.title if job else ""), limit=limit, session=s,
        )
        s.commit()
        return {
            "company": name,
            "domain": domain,
            "count": len(people),
            "people": [
                p.as_dict() | {"relevance": round(
                    registry.relevance(p, job.title if job else ""), 2)}
                for p in people
            ],
        }


class ImportPerson(BaseModel):
    company_id: int
    first_name: str
    last_name: str = ""
    title: str = ""
    linkedin_url: str = ""
    email: str = ""
    provider: str = "manual"
    provider_id: str = ""
    headline: str = ""
    profile: dict = {}
    enrich: bool = True


@router.post("/sourcing/import")
def import_person(body: ImportPerson) -> dict:
    """Turn a search result into a Contact. Enrichment spends credits."""
    with SessionLocal() as s:
        company = s.get(Company, body.company_id)
        if not company:
            raise HTTPException(404, "company not found")

        person = SourcedPerson(
            provider=body.provider, provider_id=body.provider_id,
            first_name=body.first_name, last_name=body.last_name,
            title=body.title, headline=body.headline,
            linkedin_url=body.linkedin_url, email=body.email,
            email_status="verified" if body.email else "unavailable",
            company_name=company.name, profile=body.profile or {},
        )
        if body.enrich:
            person = registry.enrich_person(person, session=s)

        existing = autopilot._existing_contact(s, company.id, person)
        if existing:
            existing.email = existing.email or person.email
            existing.headline = existing.headline or person.headline
            existing.profile_json = existing.profile_json or person.profile
            s.commit()
            return existing.as_dict() | {"created": False}

        contact = Contact(
            company_id=company.id, first_name=person.first_name,
            last_name=person.last_name, role_title=person.title,
            linkedin_url=person.linkedin_url, email=person.email,
            email_source=person.provider if person.has_email else "manual",
            email_verified=(person.email_status == "verified"),
            persona=person.persona, headline=person.headline,
            profile_json=person.profile, sourced_from=person.provider,
            provider_person_id=person.provider_id,
        )
        s.add(contact)
        if company.status == "not_started":
            company.status = "researching"
        s.commit()
        return contact.as_dict() | {"created": True}


@router.post("/autopilot/job/{job_id}")
def autopilot_job(
    job_id: int,
    max_contacts: int | None = Query(default=None, ge=1, le=10),
    require_email: bool = Query(default=True),
) -> dict:
    """Source -> hook -> draft -> queue for one opening. Sends nothing."""
    with SessionLocal() as s:
        job = s.get(Job, job_id)
        if not job:
            raise HTTPException(404, "job not found")
        result = autopilot.run_for_job(s, job, max_contacts=max_contacts,
                                       require_email=require_email)
        s.commit()
        return result


class BulkAutopilotIn(BaseModel):
    job_ids: list[int] = Field(min_length=1, max_length=25)
    max_contacts: int | None = Field(default=None, ge=1, le=10)
    require_email: bool = True


@router.post("/autopilot/jobs")
def autopilot_jobs(body: BulkAutopilotIn) -> dict:
    """Source -> hook -> draft -> queue for a hand-picked set of openings.

    This is the "I ticked these six jobs" path. It spends sourcing credits,
    so the budget is checked before the run and reported after: a silent
    halfway-through-the-list exhaustion is the failure worth avoiding. Jobs
    are processed in the order given and the run stops cleanly when the
    provider budget is gone, rather than logging the same error per job.
    """
    with SessionLocal() as s:
        before = registry.remaining_budget(s)
        runs, missing = [], []
        for job_id in body.job_ids:
            job = s.get(Job, job_id)
            if job is None:
                missing.append(job_id)
                continue
            if not registry.any_budget_left(s):
                runs.append({"job_id": job_id, "job_title": job.title,
                             "company": job.company, "found": 0, "queued": 0,
                             "contacts": [],
                             "skipped": [{"reason": "sourcing budget exhausted — "
                                          "remaining jobs not attempted"}]})
                continue
            runs.append(autopilot.run_for_job(
                s, job, max_contacts=body.max_contacts,
                require_email=body.require_email))
        s.commit()
        after = registry.remaining_budget(s)

    spent = {k: before.get(k, 0) - v for k, v in after.items()
             if before.get(k, 0) != v}
    return {
        "jobs": len(body.job_ids),
        "queued": sum(r["queued"] for r in runs),
        "found": sum(r["found"] for r in runs),
        "missing_job_ids": missing,
        "credits_spent": spent,
        "credits_remaining": after,
        "runs": runs,
    }


@router.post("/autopilot/daily")
def autopilot_daily(
    min_score: int | None = Query(default=None, ge=0, le=100),
    max_jobs: int = Query(default=3, ge=1, le=10),
    max_contacts: int | None = Query(default=None, ge=1, le=10),
) -> dict:
    """Autopilot across today's strongest unworked openings."""
    with SessionLocal() as s:
        result = autopilot.run_daily(s, min_score=min_score, max_jobs=max_jobs,
                                     max_contacts=max_contacts)
        s.commit()
        return result
