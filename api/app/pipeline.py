"""Headless daily run, for GitHub Actions.

The HTTP app has the same chain behind POST /pipeline/run, but scoring is
paced at ~6s per job to stay inside Gemini's free tier, so a full run takes
roughly fifteen minutes. No serverless platform allows that — Vercel caps a
function at 300s on every plan. So the schedule lives in Actions, which is
free on a public repo and measured in hours, and talks to Supabase directly
rather than through the API.

    python -m app.pipeline

Reads its switches from the environment so the workflow file stays the only
place they are configured:
    SCORE_LIMIT   how many jobs to score this run (default 60)
    ADZUNA        "true" to also spend Adzuna's finite test allowance
    AUTOPILOT     "true" to source contacts and queue drafts (spends credits)
"""
import logging
import os
import sys

from . import config
from .db import SessionLocal, init_db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("jobpilot.pipeline")


def _flag(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in {"1", "true", "yes", "on"}


def main() -> int:
    import time

    from .db import Job, upsert_job
    from .ingest.sources import fetch_all
    from .scoring.engine import score_job

    # Actions is the one place that owns schema changes: the serverless API
    # skips init_db so it never pays DDL latency on a cold start.
    init_db()

    targets = config.load_targets()
    if _flag("ADZUNA"):
        manual = targets.get("adzuna_queries_manual") or []
        targets = {**targets, "adzuna_queries": manual}
        log.warning("Adzuna enabled: spending %d of a finite 25-call allowance",
                    len(manual))

    fetched = fetch_all(targets)
    new = 0
    with SessionLocal() as s:
        for j in fetched:
            if upsert_job(s, **j):
                new += 1
        s.commit()
    log.info("ingest: %d fetched, %d new", len(fetched), new)

    limit = int(os.getenv("SCORE_LIMIT") or 60)
    profile = config.load_profile()
    scored = failed = 0
    with SessionLocal() as s:
        pending = (s.query(Job)
                   .filter(Job.fit_score.is_(None), Job.status == "found")
                   .order_by(Job.posted_at.desc().nullslast(),
                             Job.created_at.desc())
                   .limit(limit).all())
        log.info("scoring %d job(s)", len(pending))
        for i, job in enumerate(pending):
            if i:
                time.sleep(config.SCORE_DELAY_SECONDS)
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
            job.pitch_line = result.get("pitch_line")
            scored += 1
            # Commit per job: a 15-minute run that dies at minute 14 should
            # not throw away fourteen minutes of paid LLM calls.
            s.commit()
    log.info("score: %d scored, %d failed", scored, failed)

    if _flag("AUTOPILOT"):
        from .outreach import autopilot as autopilot_mod
        with SessionLocal() as s:
            res = autopilot_mod.run_daily(s)
            s.commit()
        log.info("autopilot: %s", res)

    try:
        # Reuse the HTTP app's digest rather than restating it here — two
        # copies of "what goes in the morning message" would drift apart.
        from .main import digest as build_and_send_digest
        log.info("digest: %s", build_and_send_digest())
    except Exception as e:  # noqa: BLE001 — a failed digest must not fail the run
        log.warning("digest failed: %s", e)

    log.info("done — %d new jobs, %d scored", new, scored)
    return 0


if __name__ == "__main__":
    sys.exit(main())
