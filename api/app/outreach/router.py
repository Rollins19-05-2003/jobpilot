"""Outreach Engine endpoints: tiered target companies + real-human contacts.

The subsystem is deliberately draft-only: JobPilot researches, drafts and
tracks, but a human presses Send. That keeps it inside every platform's ToS
and every mail provider's good graces.
"""
import logging
from datetime import datetime, timedelta, timezone

import csv
import io

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel

from .. import config, gmail, telegram
from ..db import (COMPANY_STATUSES, CONTACT_STATUSES, DRAFT_STATUSES,
                  EMAIL_SOURCES, PERSONAS, PRIORITIES, TEMPLATE_VERSIONS,
                  Company, Contact, Job, OutreachDraft, SessionLocal,
                  record_send, sends_today)
from . import drafter

log = logging.getLogger("jobpilot.outreach")

router = APIRouter(tags=["outreach"])


# ---------------------------------------------------------------- companies

@router.post("/companies/seed")
def seed_companies() -> dict:
    """Load profile/companies.json into the DB. Idempotent — matches by name,
    never overwrites rows you have started working (status/notes survive)."""
    entries = config.load_companies()
    if not entries:
        raise HTTPException(400, "profile/companies.json missing or empty")
    seeded = skipped = 0
    with SessionLocal() as s:
        for e in entries:
            if s.query(Company).filter(Company.name == e["name"]).first():
                skipped += 1
                continue
            notes = "⚠️ verify company still exists / is hiring before outreach" if e.get("verify") else ""
            s.add(Company(
                name=e["name"], tier=e.get("tier"), tier_label=e.get("tier_label", ""),
                hq_location=e.get("hq_location", ""), why_target=e.get("why_target", ""),
                linkedin_people_url=e.get("linkedin_people_url", ""),
                careers_url=e.get("careers_url", ""),
                priority=e.get("priority", "med"), notes=notes,
            ))
            seeded += 1
        s.commit()
    return {"seeded": seeded, "skipped_existing": skipped, "total_in_file": len(entries)}


@router.get("/companies")
def list_companies(
    tier: int | None = Query(default=None, ge=1, le=5),
    status: str | None = Query(default=None),
    priority: str | None = Query(default=None),
) -> list[dict]:
    with SessionLocal() as s:
        q = s.query(Company)
        if tier:
            q = q.filter(Company.tier == tier)
        if status:
            q = q.filter(Company.status == status)
        if priority:
            q = q.filter(Company.priority == priority)
        return [c.as_dict() for c in q.order_by(Company.tier, Company.name).all()]


class CompanyUpdate(BaseModel):
    status: str | None = None
    priority: str | None = None
    notes: str | None = None


@router.patch("/companies/{company_id}")
def update_company(company_id: int, body: CompanyUpdate) -> dict:
    if body.status and body.status not in COMPANY_STATUSES:
        raise HTTPException(400, f"status must be one of {COMPANY_STATUSES}")
    if body.priority and body.priority not in PRIORITIES:
        raise HTTPException(400, f"priority must be one of {PRIORITIES}")
    with SessionLocal() as s:
        company = s.get(Company, company_id)
        if not company:
            raise HTTPException(404, "company not found")
        for field in ("status", "priority", "notes"):
            value = getattr(body, field)
            if value is not None:
                setattr(company, field, value)
        s.commit()
        return company.as_dict()


# ----------------------------------------------------------------- contacts

class ContactIn(BaseModel):
    company_id: int | None = None
    company: str | None = None          # convenience: resolve by name instead
    first_name: str
    last_name: str = ""
    role_title: str = ""
    linkedin_url: str = ""
    email: str = ""
    email_source: str = "manual"
    email_verified: bool = False
    persona: str = "recruiter"
    hook: str = ""
    notes: str = ""


@router.post("/contacts")
def create_contact(body: ContactIn) -> dict:
    if body.persona not in PERSONAS:
        raise HTTPException(400, f"persona must be one of {PERSONAS}")
    if body.email_source not in EMAIL_SOURCES:
        raise HTTPException(400, f"email_source must be one of {EMAIL_SOURCES}")
    with SessionLocal() as s:
        company = None
        if body.company_id:
            company = s.get(Company, body.company_id)
        elif body.company:
            company = s.query(Company).filter(Company.name.ilike(body.company)).first()
        if not company:
            raise HTTPException(404, "company not found — pass a valid company_id or company name (seed companies first)")
        contact = Contact(
            company_id=company.id, first_name=body.first_name, last_name=body.last_name,
            role_title=body.role_title, linkedin_url=body.linkedin_url,
            email=body.email, email_source=body.email_source,
            email_verified=body.email_verified, persona=body.persona,
            hook=body.hook, notes=body.notes,
        )
        s.add(contact)
        if company.status == "not_started":
            company.status = "researching"
        s.commit()
        return contact.as_dict()


@router.get("/contacts")
def list_contacts(
    status: str | None = Query(default=None),
    company_id: int | None = Query(default=None),
    persona: str | None = Query(default=None),
) -> list[dict]:
    with SessionLocal() as s:
        q = s.query(Contact)
        if status:
            q = q.filter(Contact.status == status)
        if company_id:
            q = q.filter(Contact.company_id == company_id)
        if persona:
            q = q.filter(Contact.persona == persona)
        return [c.as_dict() for c in q.order_by(Contact.created_at.desc()).limit(500).all()]


class ContactUpdate(BaseModel):
    status: str | None = None
    email: str | None = None
    email_source: str | None = None
    email_verified: bool | None = None
    hook: str | None = None
    outcome: str | None = None
    notes: str | None = None
    follow_up_sent: bool | None = None


@router.patch("/contacts/{contact_id}")
def update_contact(contact_id: int, body: ContactUpdate) -> dict:
    if body.status and body.status not in CONTACT_STATUSES:
        raise HTTPException(400, f"status must be one of {CONTACT_STATUSES}")
    if body.email_source and body.email_source not in EMAIL_SOURCES:
        raise HTTPException(400, f"email_source must be one of {EMAIL_SOURCES}")
    with SessionLocal() as s:
        contact = s.get(Contact, contact_id)
        if not contact:
            raise HTTPException(404, "contact not found")
        for field in ("status", "email", "email_source", "email_verified",
                      "hook", "outcome", "notes", "follow_up_sent"):
            value = getattr(body, field)
            if value is not None:
                setattr(contact, field, value)
        now = datetime.now(timezone.utc)
        # Stamp the clock the moment you mark a contact sent — follow-up
        # discipline depends on date_sent being reliable.
        if body.status == "sent" and contact.date_sent is None:
            contact.date_sent = now
        if body.follow_up_sent and contact.follow_up_date is None:
            contact.follow_up_date = now
        if body.status == "sent" and contact.company and contact.company.status in ("not_started", "researching"):
            contact.company.status = "outreaching"
        s.commit()
        return contact.as_dict()


# ------------------------------------------------------------------- drafts

@router.post("/outreach/draft/{contact_id}")
def draft_outreach(contact_id: int, version: str | None = Query(default=None),
                   job_id: int | None = Query(default=None)) -> dict:
    """Generate an outreach draft for a contact. version=A|B|followup|opening;
    if omitted, picked from persona (eng_manager -> B, everyone else -> A),
    or 'opening' when a job_id is supplied. Drafts are never auto-sent."""
    with SessionLocal() as s:
        contact = s.get(Contact, contact_id)
        if not contact:
            raise HTTPException(404, "contact not found")
        if not (contact.hook or "").strip():
            raise HTTPException(
                400,
                "contact has no hook — add one specific line about them/their team first "
                "(PATCH /contacts/{id}). Hook-less emails are generic spam and burn contacts.",
            )
        if version is None:
            version = ("opening" if job_id
                       else "B" if contact.persona == "eng_manager" else "A")
        if version not in TEMPLATE_VERSIONS:
            raise HTTPException(400, f"version must be one of {TEMPLATE_VERSIONS}")

        job = s.get(Job, job_id) if job_id else None
        if job_id and not job:
            raise HTTPException(404, "job not found")
        if version == "opening" and job is None:
            raise HTTPException(400, "version=opening needs a job_id to write about")

        original = None
        if version == "followup":
            last = (
                s.query(OutreachDraft)
                .filter(OutreachDraft.contact_id == contact_id,
                        OutreachDraft.template_version != "followup")
                .order_by(OutreachDraft.generated_at.desc()).first()
            )
            if not last:
                raise HTTPException(400, "no original draft to follow up on — draft version A or B first")
            original = {"subject": last.subject, "body": last.body}

        company = contact.company.as_dict() if contact.company else {}
        contact_dict = contact.as_dict() | {"profile": contact.profile_json or {}}
        job_dict = (job.as_dict() | {"jd_text": job.jd_text or ""}) if job else None
        result = drafter.draft(
            profile=config.load_profile(), contact=contact_dict,
            company=company, version=version, original=original, job=job_dict,
        )
        if result is None:
            raise HTTPException(502, "drafting failed — check GEMINI_API_KEY and API logs")

        row = OutreachDraft(
            contact_id=contact_id, template_version=version,
            subject=result["subject"], body=result["body"],
            status="draft", job_id=job.id if job else None,
            to_email=contact.email or "",
        )
        s.add(row)
        if contact.status == "identified":
            contact.status = "drafted"
        s.commit()
        return row.as_dict()


@router.get("/outreach/drafts")
def list_drafts(contact_id: int | None = Query(default=None)) -> list[dict]:
    with SessionLocal() as s:
        q = s.query(OutreachDraft)
        if contact_id:
            q = q.filter(OutreachDraft.contact_id == contact_id)
        return [d.as_dict() for d in q.order_by(OutreachDraft.generated_at.desc()).limit(200).all()]


class DraftUpdate(BaseModel):
    subject: str | None = None
    body: str | None = None


@router.patch("/outreach/drafts/{draft_id}")
def update_draft(draft_id: int, body: DraftUpdate) -> dict:
    """Save your manual edits back so the tracker/export reflects what you actually sent."""
    with SessionLocal() as s:
        row = s.get(OutreachDraft, draft_id)
        if not row:
            raise HTTPException(404, "draft not found")
        if body.subject is not None:
            row.subject = body.subject
        if body.body is not None:
            row.body = body.body
        row.edited = True
        s.commit()
        return row.as_dict()


# ----------------------------------------------- follow-up discipline + stats

def due_followups(session) -> list[Contact]:
    """Sent (or opened) >= FOLLOW_UP_AFTER_DAYS days ago, no reply, no follow-up yet.
    'opened' counts too — an opened-but-unanswered email is prime follow-up material."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=config.FOLLOW_UP_AFTER_DAYS)
    return (
        session.query(Contact)
        .filter(
            Contact.status.in_(["sent", "opened"]),
            Contact.follow_up_sent.is_(False),
            Contact.date_sent.isnot(None),
            Contact.date_sent <= cutoff,
        )
        .order_by(Contact.date_sent)
        .all()
    )


@router.get("/outreach/followups-due")
def followups_due() -> list[dict]:
    with SessionLocal() as s:
        return [c.as_dict() for c in due_followups(s)]


@router.get("/outreach/stats")
def outreach_stats() -> dict:
    with SessionLocal() as s:
        total = s.query(Contact).count()
        sent = s.query(Contact).filter(Contact.date_sent.isnot(None)).count()
        follow_ups_sent = s.query(Contact).filter(Contact.follow_up_sent.is_(True)).count()
        replies = s.query(Contact).filter(Contact.status.in_(["replied", "meeting"])).count()
        meetings = s.query(Contact).filter(Contact.status == "meeting").count()
        by_status = {
            status: s.query(Contact).filter(Contact.status == status).count()
            for status in CONTACT_STATUSES
        }
        companies_touched = (
            s.query(Contact.company_id).filter(Contact.date_sent.isnot(None)).distinct().count()
        )
        stats = {
            "contacts_total": total,
            "sent": sent,
            "follow_ups_sent": follow_ups_sent,
            "replies": replies,
            "meetings": meetings,
            "reply_rate_pct": round(100 * replies / sent, 1) if sent else 0.0,
            "followups_due": len(due_followups(s)),
            "companies_touched": companies_touched,
            "by_status": by_status,
        }
    # The one rule that matters: volume without replies means the MESSAGE is
    # broken, not the market. Surface it loudly instead of letting sends pile up.
    if sent >= 30 and replies == 0:
        stats["advice"] = "0% reply rate after 30+ sends — STOP sending and rewrite your hook."
    return stats


@router.post("/outreach/weekly-review")
def weekly_review() -> dict:
    """Monday-morning Telegram summary — n8n hits this weekly."""
    stats = outreach_stats()
    text = telegram.build_weekly_review(stats)
    sent = telegram.send(text)
    return {"sent": sent, "stats": stats}


# ------------------------------------------------- the approve → send gate

@router.get("/outreach/queue")
def outreach_queue(
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict]:
    """Drafts waiting on a human. Defaults to everything not yet sent."""
    if status and status not in DRAFT_STATUSES:
        raise HTTPException(400, f"status must be one of {DRAFT_STATUSES}")
    with SessionLocal() as s:
        q = s.query(OutreachDraft)
        q = (q.filter(OutreachDraft.status == status) if status
             else q.filter(OutreachDraft.status.in_(["draft", "queued", "approved", "failed"])))
        rows = q.order_by(OutreachDraft.generated_at.desc()).limit(limit).all()
        return [r.as_dict() for r in rows]


@router.get("/outreach/send-list")
def send_list(
    status: str | None = Query(default=None),
    job_id: int | None = Query(default=None),
) -> list[dict]:
    """Flat, paste-ready outreach list: who, where, subject, body.

    This is the no-Gmail path. Everything needed to send by hand is on one
    row, so the dashboard can offer a copy button per message and a CSV of
    the lot. Drafts with no address are excluded — a row you cannot send is
    noise in a list whose whole purpose is sending.
    """
    with SessionLocal() as s:
        q = s.query(OutreachDraft)
        q = (q.filter(OutreachDraft.status == status) if status
             else q.filter(OutreachDraft.status.in_(["draft", "queued", "approved"])))
        if job_id is not None:
            q = q.filter(OutreachDraft.job_id == job_id)
        rows = q.order_by(OutreachDraft.generated_at.desc()).all()
        # Built inside the session on purpose: these rows walk the contact
        # relationship, which raises DetachedInstanceError once it closes.
        out = []
        for r in rows:
            d = r.as_dict()
            if not (d.get("to_email") or "").strip():
                continue
            contact = r.contact
            out.append({
                "draft_id": d["id"],
                "company": d["company"],
                "contact": d["contact"],
                "role_title": contact.role_title if contact else "",
                "email": d["to_email"],
                "persona": contact.persona if contact else "",
                "opening": d["job_title"],
                "subject": d["subject"],
                "body": d["body"],
                "status": d["status"],
                "email_verified": bool(contact.email_verified) if contact else False,
            })
        return out


@router.get("/outreach/send-list.csv")
def send_list_csv(status: str | None = Query(default=None),
                  job_id: int | None = Query(default=None)) -> Response:
    """The same list as a spreadsheet, for mail-merge or manual sending."""
    rows = send_list(status=status, job_id=job_id)
    buf = io.StringIO()
    cols = ["company", "contact", "role_title", "email", "persona",
            "opening", "subject", "body", "email_verified", "status"]
    # QUOTE_ALL because bodies contain commas and newlines, and a CSV that
    # breaks when opened in Excel is worse than no CSV.
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore",
                       quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    w.writeheader()
    w.writerows(rows)
    return Response(
        content=buf.getvalue().encode("utf-8-sig"),   # BOM so Excel reads UTF-8
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="jobpilot-outreach.csv"'},
    )


@router.get("/outreach/send-budget")
def send_budget() -> dict:
    """How many more emails today's rail allows."""
    with SessionLocal() as s:
        used = sends_today(s)
    return {
        "sent_today": used,
        "daily_cap": config.MAX_SENDS_PER_DAY,
        "remaining": max(0, config.MAX_SENDS_PER_DAY - used),
        "gmail_configured": gmail.configured(),
    }


@router.post("/outreach/approve/{draft_id}")
def approve_draft(draft_id: int) -> dict:
    """Mark a draft fit to send. Separate from sending so the UI can show a
    reviewed-but-not-yet-sent state, and so approval is always a human act."""
    with SessionLocal() as s:
        row = s.get(OutreachDraft, draft_id)
        if not row:
            raise HTTPException(404, "draft not found")
        if row.status == "sent":
            raise HTTPException(409, "already sent")
        to = row.to_email or (row.contact.email if row.contact else "")
        if not to or "@" not in to:
            raise HTTPException(400, "no email address for this contact — add one first")
        row.to_email = to
        row.status = "approved"
        row.approved_at = datetime.now(timezone.utc)
        s.commit()
        return row.as_dict()


@router.post("/outreach/discard/{draft_id}")
def discard_draft(draft_id: int) -> dict:
    with SessionLocal() as s:
        row = s.get(OutreachDraft, draft_id)
        if not row:
            raise HTTPException(404, "draft not found")
        if row.status == "sent":
            raise HTTPException(409, "already sent — cannot discard")
        row.status = "discarded"
        s.commit()
        return row.as_dict()


@router.post("/outreach/send/{draft_id}")
def send_draft(draft_id: int, approve: bool = Query(default=False)) -> dict:
    """Send an approved draft through Gmail.

    `approve=true` collapses review and send into the single click the
    dashboard uses — the human is still the one causing it. What cannot be
    collapsed is the daily cap: it is checked here, server-side, every time.
    """
    with SessionLocal() as s:
        row = s.get(OutreachDraft, draft_id)
        if not row:
            raise HTTPException(404, "draft not found")
        if row.status == "sent":
            raise HTTPException(409, "already sent")
        if row.status != "approved" and not approve:
            raise HTTPException(
                409, f"draft is '{row.status}' — approve it first, or call with ?approve=true")

        used = sends_today(s)
        if used >= config.MAX_SENDS_PER_DAY:
            raise HTTPException(
                429,
                f"daily send cap reached ({used}/{config.MAX_SENDS_PER_DAY}). "
                "This rail is what keeps the sending address out of spam folders.",
            )

        contact = row.contact
        to = row.to_email or (contact.email if contact else "")
        if not to or "@" not in to:
            raise HTTPException(400, "no email address for this contact")

        ok, detail = gmail.send(to, row.subject or "", row.body or "")
        now = datetime.now(timezone.utc)
        if not ok:
            row.status = "failed"
            row.error = detail[:2000]
            s.commit()
            raise HTTPException(502, f"send failed: {detail}")

        row.status = "sent"
        row.sent_at = now
        row.gmail_message_id = detail
        row.error = ""
        row.to_email = to
        if row.approved_at is None:
            row.approved_at = now
        record_send(s, row.id, to)

        # Stamping date_sent is what puts this contact into the follow-up
        # queue five days from now — no separate scheduler needed.
        if contact:
            if contact.date_sent is None:
                contact.date_sent = now
            if contact.status in ("identified", "drafted"):
                contact.status = "sent"
            if contact.company and contact.company.status in ("not_started", "researching"):
                contact.company.status = "outreaching"
        s.commit()
        return row.as_dict() | {"sent_today": used + 1,
                                "remaining_today": max(0, config.MAX_SENDS_PER_DAY - used - 1)}
