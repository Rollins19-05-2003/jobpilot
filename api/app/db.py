"""Storage: SQLAlchemy models + dedup. SQLite locally, Postgres in prod.

Tables: jobs (Phase 1), companies / contacts / outreach_drafts (Outreach
Engine), provider_usage (free-tier budget ledger for sourcing APIs).

Still no Alembic, but `ensure_columns()` now closes the gap the README used to
warn about: on startup it diffs each mapped table against the live schema and
issues ADD COLUMN for anything missing. That covers the only migration this
project has ever actually needed — new nullable columns — on both SQLite and
Postgres, without losing local data. Type changes and drops still need hands.
"""
import hashlib
import logging
from datetime import date, datetime, timezone

from sqlalchemy import (JSON, Boolean, Column, Date, DateTime, ForeignKey,
                        Integer, String, Text, UniqueConstraint, create_engine,
                        inspect, text)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker

from . import config

log = logging.getLogger("jobpilot.db")

# Supabase's pooler drops idle connections; pre-ping avoids handing a dead one
# to a request. Harmless on SQLite.
_engine_kwargs: dict = {"future": True, "pool_pre_ping": True}
if config.DATABASE_URL.startswith("sqlite"):
    _engine_kwargs.pop("pool_pre_ping")
elif config.SERVERLESS:
    # On Vercel every invocation may land on a fresh instance, so SQLAlchemy's
    # own pool has nothing to reuse and only holds Postgres connections open
    # that nobody will claim. Supabase's pooler is the real pool; ours just
    # leaks against it. NullPool opens and closes per checkout instead.
    from sqlalchemy.pool import NullPool
    _engine_kwargs["poolclass"] = NullPool

engine = create_engine(config.DATABASE_URL, **_engine_kwargs)
SessionLocal = sessionmaker(bind=engine, autoflush=False, future=True)
Base = declarative_base()

# Pipeline statuses, in order
STATUSES = ["found", "shortlisted", "applied", "replied", "interview", "offer", "rejected", "skipped"]

# Outreach enums (validated at the API layer, stored as plain strings)
COMPANY_STATUSES = ["not_started", "researching", "outreaching", "paused", "done"]
PRIORITIES = ["high", "med", "low"]
CONTACT_STATUSES = ["identified", "drafted", "sent", "opened", "replied", "meeting", "closed"]
PERSONAS = ["recruiter", "ta", "eng_manager"]
EMAIL_SOURCES = ["hunter", "snov", "rocketreach", "apollo", "pdl", "findthatlead", "manual"]
TEMPLATE_VERSIONS = ["A", "B", "followup", "opening"]

# Draft lifecycle. A draft only leaves the building via approved -> sent, and
# only a human can make the approved transition.
DRAFT_STATUSES = ["draft", "queued", "approved", "sent", "failed", "discarded"]


class Job(Base):
    __tablename__ = "jobs"

    id = Column(Integer, primary_key=True)
    dedup_hash = Column(String(64), unique=True, index=True, nullable=False)
    source = Column(String(32))            # greenhouse | lever | manual
    company = Column(String(128))
    title = Column(String(256))
    location = Column(String(256))
    url = Column(String(512))
    jd_text = Column(Text)

    # Scoring results (filled by Gemini)
    fit_score = Column(Integer, nullable=True)
    verdict = Column(String(512), nullable=True)
    matched_skills = Column(JSON, nullable=True)
    gaps = Column(JSON, nullable=True)
    pitch_line = Column(Text, nullable=True)

    status = Column(String(32), default="found", index=True)
    # posted_at is the employer's publication date; created_at is when we
    # first saw it. They diverge badly on the first crawl of an old board,
    # which is exactly when "recent" matters most.
    posted_at = Column(DateTime, nullable=True, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    scored_at = Column(DateTime, nullable=True)

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "source": self.source,
            "company": self.company,
            "title": self.title,
            "location": self.location,
            "url": self.url,
            "fit_score": self.fit_score,
            "verdict": self.verdict,
            "matched_skills": self.matched_skills,
            "gaps": self.gaps,
            "pitch_line": self.pitch_line,
            "status": self.status,
            "posted_at": self.posted_at.isoformat() if self.posted_at else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class Company(Base):
    __tablename__ = "companies"

    id = Column(Integer, primary_key=True)
    name = Column(String(128), unique=True, index=True, nullable=False)
    tier = Column(Integer)                     # 1..5
    tier_label = Column(String(64))            # "Big Tech", "Unicorn", ...
    hq_location = Column(String(128))
    why_target = Column(Text)                  # one specific line, tied to my stack
    linkedin_people_url = Column(String(512))  # pre-built recruiter people-search
    careers_url = Column(String(512))
    domain = Column(String(128), default="")   # apollo/hunter key off the domain
    priority = Column(String(8), default="med")            # high | med | low
    status = Column(String(32), default="not_started", index=True)
    notes = Column(Text, default="")
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    contacts = relationship("Contact", back_populates="company")

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "tier": self.tier,
            "tier_label": self.tier_label,
            "hq_location": self.hq_location,
            "why_target": self.why_target,
            "linkedin_people_url": self.linkedin_people_url,
            "careers_url": self.careers_url,
            "domain": self.domain,
            "priority": self.priority,
            "status": self.status,
            "notes": self.notes,
            "contacts": len(self.contacts),
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class Contact(Base):
    __tablename__ = "contacts"

    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, ForeignKey("companies.id"), index=True, nullable=False)
    first_name = Column(String(64), nullable=False)
    last_name = Column(String(64), default="")
    role_title = Column(String(128), default="")
    linkedin_url = Column(String(512), default="")
    email = Column(String(256), default="")
    email_source = Column(String(32), default="manual")   # hunter | snov | apollo | ... | manual
    email_verified = Column(Boolean, default=False)
    persona = Column(String(32), default="recruiter")     # recruiter | ta | eng_manager
    hook = Column(Text, default="")                       # ONE specific line about them/their team
    status = Column(String(32), default="identified", index=True)
    date_sent = Column(DateTime, nullable=True)
    follow_up_sent = Column(Boolean, default=False)
    follow_up_date = Column(DateTime, nullable=True)
    outcome = Column(Text, default="")
    notes = Column(Text, default="")
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    # --- sourcing engine ---
    headline = Column(String(512), default="")   # their LinkedIn headline
    profile_json = Column(JSON, nullable=True)   # normalised profile from the provider
    sourced_from = Column(String(32), default="manual")  # apollo | pdl | manual
    hook_auto = Column(Boolean, default=False)   # was the hook LLM-generated?
    provider_person_id = Column(String(128), default="", index=True)

    company = relationship("Company", back_populates="contacts")
    drafts = relationship("OutreachDraft", back_populates="contact")

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "company_id": self.company_id,
            "company": self.company.name if self.company else None,
            "first_name": self.first_name,
            "last_name": self.last_name,
            "role_title": self.role_title,
            "linkedin_url": self.linkedin_url,
            "email": self.email,
            "email_source": self.email_source,
            "email_verified": self.email_verified,
            "persona": self.persona,
            "hook": self.hook,
            "hook_auto": bool(self.hook_auto),
            "headline": self.headline,
            "sourced_from": self.sourced_from,
            "status": self.status,
            "date_sent": self.date_sent.isoformat() if self.date_sent else None,
            "follow_up_sent": self.follow_up_sent,
            "follow_up_date": self.follow_up_date.isoformat() if self.follow_up_date else None,
            "outcome": self.outcome,
            "notes": self.notes,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class OutreachDraft(Base):
    __tablename__ = "outreach_drafts"

    id = Column(Integer, primary_key=True)
    contact_id = Column(Integer, ForeignKey("contacts.id"), index=True, nullable=False)
    template_version = Column(String(16))      # A | B | followup | opening
    subject = Column(String(256))
    body = Column(Text)
    generated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    edited = Column(Boolean, default=False)

    # --- approve-then-send pipeline ---
    status = Column(String(16), default="draft", index=True)
    job_id = Column(Integer, ForeignKey("jobs.id"), nullable=True, index=True)
    to_email = Column(String(256), default="")
    approved_at = Column(DateTime, nullable=True)
    sent_at = Column(DateTime, nullable=True)
    gmail_message_id = Column(String(128), default="")
    error = Column(Text, default="")

    contact = relationship("Contact", back_populates="drafts")
    job = relationship("Job")

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "contact_id": self.contact_id,
            "contact": (f"{self.contact.first_name} {self.contact.last_name}".strip()
                        if self.contact else None),
            "company": (self.contact.company.name
                        if self.contact and self.contact.company else None),
            "template_version": self.template_version,
            "subject": self.subject,
            "body": self.body,
            "status": self.status or "draft",
            "job_id": self.job_id,
            "job_title": self.job.title if self.job else None,
            "to_email": self.to_email or (self.contact.email if self.contact else ""),
            "generated_at": self.generated_at.isoformat() if self.generated_at else None,
            "approved_at": self.approved_at.isoformat() if self.approved_at else None,
            "sent_at": self.sent_at.isoformat() if self.sent_at else None,
            "gmail_message_id": self.gmail_message_id,
            "error": self.error,
            "edited": self.edited,
        }


class ProviderUsage(Base):
    """Monthly ledger for paid-by-credit APIs on their free tiers.

    The providers enforce their own limits, but finding out by getting a 402
    mid-run is a bad way to learn. This counts locally and refuses first.
    """
    __tablename__ = "provider_usage"
    __table_args__ = (UniqueConstraint("provider", "period", name="uq_provider_period"),)

    id = Column(Integer, primary_key=True)
    provider = Column(String(32), index=True, nullable=False)   # apollo | pdl | hunter
    period = Column(String(7), nullable=False)                  # "2026-12"
    units = Column(Integer, default=0)
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class SendLog(Base):
    """One row per delivered email, for the daily-cap check.

    Derivable from outreach_drafts, but a dedicated table keeps the cap query
    O(1) on an index and survives drafts being edited or discarded later.
    """
    __tablename__ = "send_log"

    id = Column(Integer, primary_key=True)
    draft_id = Column(Integer, ForeignKey("outreach_drafts.id"), nullable=True)
    sent_on = Column(Date, index=True, nullable=False)
    to_email = Column(String(256), default="")
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


# --------------------------------------------------------------- schema

def ensure_columns() -> None:
    """Add any mapped column that the live table is missing.

    Deliberately narrow: ADD COLUMN only, nullable only. It will not drop,
    rename or retype anything, so it can never destroy data — the worst case
    is that it does nothing and a query fails loudly.
    """
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue  # create_all just made it, or will
        live = {c["name"] for c in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in live:
                continue
            if not column.nullable and column.default is None:
                log.warning("skipping NOT NULL column %s.%s — add it by hand",
                            table.name, column.name)
                continue
            ddl_type = column.type.compile(engine.dialect)
            stmt = f'ALTER TABLE {table.name} ADD COLUMN "{column.name}" {ddl_type}'
            with engine.begin() as conn:
                conn.execute(text(stmt))
            log.info("migrated: %s", stmt)
            # Python-side defaults produce no DDL default, so existing rows
            # land on NULL. Backfill the ones whose absence would change logic.
            if column.default is not None and getattr(column.default, "is_scalar", False):
                with engine.begin() as conn:
                    conn.execute(
                        text(f'UPDATE {table.name} SET "{column.name}" = :v '
                             f'WHERE "{column.name}" IS NULL'),
                        {"v": column.default.arg},
                    )


def init_db() -> None:
    """Create tables and add any missing columns.

    Skipped on serverless, where this would run DDL on every cold start to
    discover there is nothing to do — latency on the user's first request in
    exchange for nothing. The GitHub Actions pipeline calls init_db() once
    per run, which is the right place for it.
    """
    if config.SKIP_DB_INIT:
        log.info("skipping init_db (SKIP_DB_INIT set)")
        return
    Base.metadata.create_all(engine)
    ensure_columns()


# ---------------------------------------------------------------- dedup

def make_hash(company: str, title: str, location: str) -> str:
    raw = f"{company}|{title}|{location}".lower().strip()
    return hashlib.sha256(raw.encode()).hexdigest()


def upsert_job(session, *, source, company, title, location, url, jd_text,
               posted_at=None) -> "Job | None":
    """Insert a job if unseen. Returns the new Job, or None if duplicate.

    posted_at stays out of the dedup hash deliberately: the same role listed
    on two boards carries two different publication dates, and hashing them
    would make every cross-posting look unique.
    """
    h = make_hash(company, title, location)
    if session.query(Job).filter_by(dedup_hash=h).first():
        return None
    job = Job(
        dedup_hash=h, source=source, company=company, title=title,
        location=location, url=url, jd_text=jd_text[:20000],
        posted_at=posted_at,
    )
    session.add(job)
    session.flush()  # make it visible to dedup checks within the same batch
    return job


# ------------------------------------------------------- provider budget

def _period() -> str:
    now = datetime.now(timezone.utc)
    return f"{now.year:04d}-{now.month:02d}"


def usage_this_month(session, provider: str) -> int:
    row = (session.query(ProviderUsage)
           .filter_by(provider=provider, period=_period()).first())
    return row.units if row else 0


def consume(session, provider: str, units: int, budget: int) -> bool:
    """Reserve `units` against this month's budget. False if it would exceed.

    Caller commits. Charge only for calls that actually cost the provider
    something — Apollo's people-search is free, its enrichment is not.
    """
    if units <= 0:
        return True
    if budget <= 0:
        return False
    period = _period()
    row = (session.query(ProviderUsage)
           .filter_by(provider=provider, period=period).first())
    if row is None:
        row = ProviderUsage(provider=provider, period=period, units=0)
        session.add(row)
        session.flush()
    if row.units + units > budget:
        log.warning("%s budget exhausted: %d/%d used this month",
                    provider, row.units, budget)
        return False
    row.units += units
    row.updated_at = datetime.now(timezone.utc)
    return True


def sends_today(session) -> int:
    return (session.query(SendLog)
            .filter(SendLog.sent_on == datetime.now(timezone.utc).date()).count())


def record_send(session, draft_id: int | None, to_email: str) -> None:
    session.add(SendLog(draft_id=draft_id,
                        sent_on=datetime.now(timezone.utc).date(),
                        to_email=to_email))
