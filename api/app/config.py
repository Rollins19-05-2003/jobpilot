"""JobPilot configuration. Everything is env-driven — zero-cost, zero-hardcoding."""
import json
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent.parent  # repo root


def _flag(name: str, default: str = "") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _csv(name: str, default: str = "") -> list[str]:
    return [p.strip() for p in os.getenv(name, default).split(",") if p.strip()]


# --- LLM (Gemini free tier) ---
# Model cascade: the lite model bulk-scores ~30 JDs/day (high free-tier RPD);
# the stronger flash model only writes outreach drafts (a handful/day —
# gemini-3.5-flash free tier is just 20 req/day, so it can't do both).
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite")
DRAFT_MODEL = os.getenv("DRAFT_MODEL", "gemini-3.5-flash")
GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    "{model}:generateContent?key={key}"
)

# --- Telegram ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

# --- JSearch via RapidAPI (optional; free tier ~200 req/month) ---
# Aggregates Google-for-Jobs (LinkedIn/Naukri/Indeed postings) legally.
RAPIDAPI_KEY = os.getenv("RAPIDAPI_KEY", "")

# Adzuna's India index — the practical route to Naukri listings, which have
# no public API. Free tier, two values, both from developer.adzuna.com.
ADZUNA_APP_ID = os.getenv("ADZUNA_APP_ID", "")
ADZUNA_APP_KEY = os.getenv("ADZUNA_APP_KEY", "")

# A job older than this is dropped at ingest. Boards keep stale roles listed
# for months; without this, "today's openings" silently includes July's.
MAX_JOB_AGE_DAYS = int(os.getenv("MAX_JOB_AGE_DAYS", "30"))

# ------------------------------------------------------------ runtime shape
# Vercel sets VERCEL=1 in its build and function environments. Serverless
# changes two things: connection pooling is counter-productive, and running
# schema DDL on every cold start costs the user latency for no gain.
SERVERLESS = bool(os.getenv("VERCEL") or _flag("SERVERLESS", "false"))
SKIP_DB_INIT = _flag("SKIP_DB_INIT", "true" if SERVERLESS else "false")

# --- Database: SQLite locally, Supabase Postgres in production ---
def _normalise_db_url(url: str) -> str:
    """Supabase (and Heroku, and half the internet) hand out `postgres://`
    URLs. SQLAlchemy doesn't register that scheme, and plain `postgresql://`
    resolves to psycopg2, which we don't ship. Point both at psycopg 3."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


DATABASE_URL = _normalise_db_url(
    os.getenv("DATABASE_URL", f"sqlite:///{BASE_DIR / 'jobpilot.db'}")
)

# How far back the morning digest counts a job as "new". The cron runs once
# a day; 26 hours gives the window a little overlap, so a run that starts
# late reports the roles a 24-hour window would have silently dropped.
DIGEST_WINDOW_HOURS = int(os.getenv("DIGEST_WINDOW_HOURS", "26"))

# --- Scoring thresholds ---
STRONG_FIT = int(os.getenv("STRONG_FIT_THRESHOLD", "75"))
MIN_FIT_TO_KEEP = int(os.getenv("MIN_FIT_TO_KEEP", "40"))

# Pause between Gemini calls — free tier allows ~10 req/min and bursts get 429s.
# 6s ≈ 10/min. The daily run is a cron job; nobody is waiting on it.
SCORE_DELAY_SECONDS = float(os.getenv("SCORE_DELAY_SECONDS", "6"))

# --- Target companies (Greenhouse / Lever board slugs) ---
# Find a company's slug from its careers page URL:
#   boards.greenhouse.io/<slug>   |   jobs.lever.co/<slug>
TARGETS_FILE = BASE_DIR / "profile" / "targets.json"
PROFILE_FILE = BASE_DIR / "profile" / "profile.json"
COMPANIES_FILE = BASE_DIR / "profile" / "companies.json"

# --- Outreach ---
FOLLOW_UP_AFTER_DAYS = int(os.getenv("FOLLOW_UP_AFTER_DAYS", "5"))

# =====================================================================
# Platform settings — added when JobPilot moved off localhost
# =====================================================================

# --- API auth -------------------------------------------------------
# Single-user tool: one long random bearer token beats a whole auth stack.
# The Next.js dashboard holds it server-side and never ships it to a browser.
# Empty token = auth disabled, which is only safe on localhost. Deployments
# MUST set it; main.py refuses to start unprotected when REQUIRE_AUTH is on.
API_TOKEN = os.getenv("API_TOKEN", "")
REQUIRE_AUTH = _flag("REQUIRE_AUTH", "false")

# Browsers only talk to the API directly in local dev; in production the
# Next.js server proxies every call, so this list stays short.
ALLOWED_ORIGINS = _csv("ALLOWED_ORIGINS", "http://localhost:3000")

# --- Sourcing providers (all free tiers) -----------------------------
# Apollo:  people-search costs 0 credits, enrichment costs credits.
#          Free plan = 75 credits/month, 600 req/day. This is the email source.
# PDL:     100 person enrichments/month free, no credit card. Rich profile
#          data for personalisation, but contact fields are booleans on free.
# Hunter:  25 email lookups/month free — pattern fallback when Apollo is dry.
#
# NOTE: Proxycurl is deliberately absent. LinkedIn sued them and they shut
# down in 2025. Direct LinkedIn scraping is out of scope for the same reason:
# the account at risk would be the one the job search depends on.
APOLLO_API_KEY = os.getenv("APOLLO_API_KEY", "")
PDL_API_KEY = os.getenv("PDL_API_KEY", "")
HUNTER_API_KEY = os.getenv("HUNTER_API_KEY", "")

# Monthly unit budgets, enforced locally in provider_usage so a runaway loop
# can't silently burn a free tier. Set to 0 to disable a provider entirely.
APOLLO_MONTHLY_CREDITS = int(os.getenv("APOLLO_MONTHLY_CREDITS", "75"))
PDL_MONTHLY_LOOKUPS = int(os.getenv("PDL_MONTHLY_LOOKUPS", "100"))
# 50/month is the recurring free grant. A live account can briefly read
# higher (one-off promo credits, e.g. for watching their onboarding
# video) -- do NOT budget against that number, or the month after the
# bonus expires every run past credit 50 fails mid-flight.
HUNTER_MONTHLY_LOOKUPS = int(os.getenv("HUNTER_MONTHLY_LOOKUPS", "50"))

# Titles we look for when sourcing humans at a target company, by persona.
SOURCING_TITLES = {
    "recruiter": ["recruiter", "technical recruiter", "talent acquisition"],
    "ta": ["talent acquisition", "head of talent", "talent partner"],
    "eng_manager": ["engineering manager", "director of engineering",
                    "head of engineering", "vp engineering"],
}
SOURCING_MAX_PER_COMPANY = int(os.getenv("SOURCING_MAX_PER_COMPANY", "3"))

# --- Gmail send (approve-then-send) ----------------------------------
# OAuth2 against a personal Google account. JobPilot never sends without an
# explicit approve call, and never more than MAX_SENDS_PER_DAY in a day.
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REFRESH_TOKEN = os.getenv("GOOGLE_REFRESH_TOKEN", "")
GMAIL_SENDER = os.getenv("GMAIL_SENDER", "")
GMAIL_SENDER_NAME = os.getenv("GMAIL_SENDER_NAME", "")
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"

# The deliverability rail. Cold email at volume gets a domain blacklisted;
# ten a day from a real inbox does not. Enforced server-side, not in the UI.
MAX_SENDS_PER_DAY = int(os.getenv("MAX_SENDS_PER_DAY", "10"))


def load_profile() -> dict:
    return json.loads(PROFILE_FILE.read_text())


def load_companies() -> list[dict]:
    if COMPANIES_FILE.exists():
        return json.loads(COMPANIES_FILE.read_text()).get("companies", [])
    return []


def load_targets() -> dict:
    if TARGETS_FILE.exists():
        return json.loads(TARGETS_FILE.read_text())
    return {"greenhouse": [], "lever": []}
