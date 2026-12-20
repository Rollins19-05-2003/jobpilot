"""JobPilot API — the brains. A scheduler calls these endpoints daily.

Jobs pipeline:
  POST /ingest          pull fresh jobs from all target boards (deduped)
  POST /score           score all unscored jobs with Gemini
  POST /digest          send today's Telegram digest
  POST /pipeline/run    ingest -> score -> digest (+ optional autopilot)
  GET  /jobs            list jobs (filter: ?status=&min_score=)
  PATCH /jobs/{id}      update status (shortlisted/applied/replied/...)

Outreach, sourcing and the approve->send queue live in their routers.
  GET  /health          public; Cloud Run's probe hits this
  GET  /meta            what's configured, for the dashboard to render against
"""
import logging
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import config, gmail, security, telegram
from .db import STATUSES, Contact, Job, SessionLocal, init_db, upsert_job
from .export.xlsx import router as export_router
from .ingest.sources import fetch_all
from .outreach.router import router as outreach_router
from .scoring.engine import score_job
from .sourcing.registry import provider_status
from .sourcing.router import router as sourcing_router

logging.basicConfig(level=logging.INFO, format="%(name)s | %(message)s")

# Hunter and Adzuna authenticate with the key in the query string, and httpx
# logs the full request URL at INFO — which would write live API keys into
# Cloud Run's logs. Nothing here needs httpx's request log.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("jobpilot")

app = FastAPI(title="JobPilot", version="0.3.0")

# CORS is only exercised in local dev; in production the Next.js server
# proxies every call, so the browser never talks to this origin directly.
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def require_token(request: Request, call_next):
    """Bearer auth for everything except health, docs and the OAuth callback.

    A middleware rather than a route dependency so that /health stays
    reachable for Cloud Run's probe and preflights reach the CORS layer.
    """
    if (security.auth_enabled()
            and request.method != "OPTIONS"
            and request.url.path not in security.PUBLIC_PATHS):
        try:
            security.verify_token(request.headers.get("authorization"))
        except HTTPException as e:
            return JSONResponse({"detail": e.detail}, status_code=e.status_code)
    return await call_next(request)


app.include_router(outreach_router)
app.include_router(sourcing_router)
app.include_router(export_router)


@app.on_event("startup")
def _startup() -> None:
    security.startup_check()
    init_db()


@app.get("/health")
def health() -> dict:
    return {"ok": True, "model": config.GEMINI_MODEL, "version": app.version}


@app.get("/meta")
def meta() -> dict:
    """Capability report. The dashboard uses this to disable what isn't set up
    instead of letting you click a button that will 502."""
    with SessionLocal() as s:
        providers = provider_status(s)
    return {
        "version": app.version,
        "scoring_model": config.GEMINI_MODEL,
        "draft_model": config.DRAFT_MODEL,
        "gemini_configured": bool(config.GEMINI_API_KEY),
        "telegram_configured": bool(config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID),
        "gmail_configured": gmail.configured(),
        "auth_enabled": security.auth_enabled(),
        "strong_fit_threshold": config.STRONG_FIT,
        "min_fit_to_keep": config.MIN_FIT_TO_KEEP,
        "daily_send_cap": config.MAX_SENDS_PER_DAY,
        "sourcing": providers,
    }


@app.post("/ingest")
def ingest(adzuna: bool = False) -> dict:
    """Run every configured source.

    `adzuna=true` additionally spends from Adzuna's one-off test allowance.
    It is deliberately off by default: that plan grants 25 calls in total,
    not per day, so leaving it on the daily schedule would burn through it
    inside a week and then fail on every run afterwards. It is also the
    highest-yielding source we have, which is why it stays reachable on
    demand rather than being deleted.
    """
    targets = config.load_targets()
    if adzuna:
        manual = targets.get("adzuna_queries_manual") or []
        targets = {**targets, "adzuna_queries": manual}
        log.info("adzuna enabled for this run: %d queries from the test allowance",
                 len(manual))
    fetched = fetch_all(targets)
    new = 0
    with SessionLocal() as s:
        for j in fetched:
            if upsert_job(s, **j):
                new += 1
        s.commit()
    return {"fetched": len(fetched), "new": new}


@app.post("/score")
def score(limit: int = 30) -> dict:
    """Score unscored jobs. `limit` keeps us well inside Gemini's free tier."""
    import time

    profile = config.load_profile()
    scored = failed = 0
    with SessionLocal() as s:
        pending = (
            s.query(Job).filter(Job.fit_score.is_(None), Job.status == "found")
            .order_by(Job.posted_at.desc().nullslast(), Job.created_at.desc())
            .limit(limit).all()
        )
        for i, job in enumerate(pending):
            if i:
                time.sleep(config.SCORE_DELAY_SECONDS)  # stay under free-tier RPM
            result = score_job(profile, {
                "company": job.company, "title": job.title,
                "location": job.location, "jd_text": job.jd_text or "",
            })
            if result is None:
                failed += 1
                continue
            job.fit_score = result["fit_score"]
            job.verdict = result["verdict"]
            job.matched_skills = result["matched_skills"]
            job.gaps = result["gaps"]
            job.pitch_line = result["pitch_line"]
            job.scored_at = datetime.now(timezone.utc)
            if job.fit_score < config.MIN_FIT_TO_KEEP:
                job.status = "skipped"
            scored += 1
        s.commit()
    return {"scored": scored, "failed": failed}


@app.post("/digest")
def digest() -> dict:
    from .outreach.router import due_followups

    cutoff = datetime.now(timezone.utc) - timedelta(hours=config.DIGEST_WINDOW_HOURS)
    with SessionLocal() as s:
        scored = s.query(Job).filter(Job.fit_score.isnot(None), Job.status == "found")
        fresh = (scored.filter(Job.created_at >= cutoff)
                 .order_by(Job.fit_score.desc()).limit(8).all())
        # "New" is what arrived in the window. Counting every row on file and
        # calling it new made the header say the same wrong number daily.
        new_count = s.query(Job).filter(Job.created_at >= cutoff).count()
        strong_total = scored.filter(Job.fit_score >= config.STRONG_FIT).count()
        # Nothing new is the normal case on a free tier, so fall back to the
        # best open roles rather than sending an empty message — build_digest
        # labels the fallback so the two cannot be confused.
        rows = fresh or scored.order_by(Job.fit_score.desc()).limit(8).all()
        jobs = [j.as_dict() for j in rows]
        followups = [c.as_dict() for c in due_followups(s)]
        replies_pending = s.query(Contact).filter(Contact.status == "replied").count()
    outreach = telegram.build_outreach_section(followups, replies_pending)
    text = telegram.build_digest(jobs, new_count, strong_total,
                                 is_new=bool(fresh), outreach_section=outreach)
    sent = telegram.send(text)
    return {"sent": sent, "new": new_count, "strong_open": strong_total,
            "jobs_in_digest": len(jobs), "followups_due": len(followups)}


@app.post("/pipeline/run")
def pipeline_run(autopilot: bool = Query(default=False)) -> dict:
    """One-shot daily run — this is what Cloud Scheduler hits.

    `autopilot=true` additionally sources contacts and queues drafts for the
    best new openings. It still sends nothing; the queue waits for a human.
    """
    i = ingest()
    sc = score()
    out: dict = {"ingest": i, "score": sc}
    if autopilot:
        from .outreach import autopilot as autopilot_mod
        with SessionLocal() as s:
            out["autopilot"] = autopilot_mod.run_daily(s)
            s.commit()
    out["digest"] = digest()
    return out


@app.get("/jobs")
def list_jobs(
    status: str | None = Query(default=None),
    min_score: int = Query(default=0),
) -> list[dict]:
    with SessionLocal() as s:
        q = s.query(Job).filter((Job.fit_score >= min_score) | (Job.fit_score.is_(None)))
        if status:
            q = q.filter(Job.status == status)
        return [j.as_dict() for j in q.order_by(Job.fit_score.desc().nullslast()).limit(100)]


class StatusUpdate(BaseModel):
    status: str


@app.patch("/jobs/{job_id}")
def update_status(job_id: int, body: StatusUpdate) -> dict:
    if body.status not in STATUSES:
        raise HTTPException(400, f"status must be one of {STATUSES}")
    with SessionLocal() as s:
        job = s.get(Job, job_id)
        if not job:
            raise HTTPException(404, "job not found")
        job.status = body.status
        s.commit()
        return job.as_dict()


# --------------------------------------------------- Gmail OAuth bootstrap

def _redirect_uri(request: Request) -> str:
    return str(request.url_for("gmail_oauth_callback"))


@app.get("/gmail/oauth/start")
def gmail_oauth_start(request: Request) -> dict:
    """Step 1 of linking a Gmail account. Open `url` in a browser."""
    if not (config.GOOGLE_CLIENT_ID and config.GOOGLE_CLIENT_SECRET):
        raise HTTPException(400, "set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET first")
    redirect = _redirect_uri(request)
    return {"url": gmail.consent_url(redirect), "redirect_uri": redirect,
            "next": "approve in the browser, then copy refresh_token into GOOGLE_REFRESH_TOKEN"}


@app.get("/gmail/oauth/callback", name="gmail_oauth_callback")
def gmail_oauth_callback(request: Request, code: str | None = None,
                         error: str | None = None) -> dict:
    """Step 2. Google redirects here; we trade the code for a refresh token.

    The token is returned rather than persisted on purpose — it belongs in
    your secret store, not in a SQLite file that gets copied around.
    """
    if error:
        raise HTTPException(400, f"Google returned: {error}")
    if not code:
        raise HTTPException(400, "missing ?code")
    try:
        payload = gmail.exchange_code(code, _redirect_uri(request))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"token exchange failed: {e}")
    refresh = payload.get("refresh_token")
    if not refresh:
        raise HTTPException(
            400, "Google did not return a refresh_token — revoke the app at "
                 "myaccount.google.com/permissions and retry (prompt=consent is set)")
    return {"refresh_token": refresh,
            "action": "put this in GOOGLE_REFRESH_TOKEN and restart the API",
            "scope": payload.get("scope", "")}
