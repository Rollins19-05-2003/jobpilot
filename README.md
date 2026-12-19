# 🛩️ JobPilot — automated job sourcing, scoring and outreach

Every morning at 8, JobPilot pulls openings from six job sources, normalizes
them into one schema, deduplicates them, scores each against your resume with
an LLM, finds the humans hiring for the best ones, writes each of them a
personalized email grounded in their actual profile — and then stops and waits
for you to press send.

A web dashboard sits on top of it. Everything runs on free tiers.

```
Cloud Scheduler ──08:00──► POST /pipeline/run?autopilot=true
                              │
                              ├─ /ingest    6 sources ─► normalize ─► dedup ─► DB
                              ├─ /score     Gemini flash-lite ─► fit %, gaps, pitch
                              ├─ autopilot  Apollo/PDL ─► grounded hook ─► draft ─► QUEUE
                              └─ /digest    Telegram briefing
                                                 │
Next.js dashboard ◄──── you review the queue ────┘
      └─ one click ─► Gmail API ─► sent ─► follow-up surfaces in 5 days
```

| | |
|---|---|
| **API** | FastAPI · SQLAlchemy · httpx — 31 endpoints |
| **Dashboard** | Next.js 15 · React 19 · TypeScript, no UI framework |
| **LLM** | Gemini free tier, two models by task |
| **Data** | SQLite locally → Supabase Postgres in production |
| **Sourcing** | Apollo + People Data Labs, free tiers, budget-tracked |
| **Send** | Gmail API, `gmail.send` scope only, human-approved, capped |
| **Schedule** | Cloud Scheduler (2 of 3 free jobs) · n8n still works locally |
| **Tests** | 71 passing |

## What it will not do

These are deliberate and enforced in code, not just documented.

- **It never sends without you.** Every email requires an explicit approve or
  send call. There is a test asserting an unapproved draft is refused.
- **It caps sends at 10/day**, server-side. Cold email at volume is how a
  sending address gets classified as spam.
- **It refuses to invent things about people.** The hook generator must return
  the concrete fact its line rests on; if it can't, the draft is skipped
  rather than written vaguely. A hallucinated hook is a message that
  confidently tells a stranger something untrue about themselves.
- **It does not scrape LinkedIn.** LinkedIn sued Proxycurl — the largest
  commercial LinkedIn data API — and it shut down in 2025. Scraping with your
  own account risks the account your job search depends on. Licensed
  providers return the same fields for free at this volume.
- **No tracking pixels.** First-touch emails are plain text, no HTML, no links.

## Quick start (local)

```bash
cp .env.example .env          # GEMINI_API_KEY and TELEGRAM_* are enough to begin
docker compose up --build     # API :8000, dashboard :3000
```

Or without Docker:

```bash
# API
cd api && python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
set -a && . ../.env && set +a
export DATABASE_URL="sqlite:///$(cd .. && pwd)/data/jobpilot.db"
.venv/bin/python -m uvicorn app.main:app --port 8000

# Dashboard, in another shell
cd web && npm install
JOBPILOT_API_URL=http://localhost:8000 npm run dev
```

Then open http://localhost:3000, click **Seed from companies.json** on the
Companies page, and **Fetch new jobs** on Today.

### Free keys, in order of usefulness

| Key | Where | Free tier | Without it |
|---|---|---|---|
| `GEMINI_API_KEY` | [aistudio.google.com/apikey](https://aistudio.google.com/apikey) | generous | nothing scores or drafts |
| `TELEGRAM_*` | `@BotFather` → `/newbot` | unlimited | digest logs instead of sending |
| `APOLLO_API_KEY` | app.apollo.io → Settings → Integrations | 75 credits/mo | autopilot can't find people |
| `PDL_API_KEY` | dashboard.peopledatalabs.com | 100 lookups/mo, no card | thinner personalization |
| `GOOGLE_*` | Cloud Console → Gmail API | free | drafts queue but can't send |
| `RAPIDAPI_KEY` | rapidapi.com → JSearch | ~200 req/mo | no LinkedIn/Naukri job coverage |

## The dashboard

- **Today** — counts, pipeline buttons, best open roles, what's waiting on you.
- **Jobs** — every opening with its score, matched skills and gaps. *Find
  contacts & draft* runs autopilot for that one role.
- **Outreach** — the queue. Edit any draft inline, then **Approve & send**.
  Shows how many sends the daily cap has left.
- **Companies** — the 50 tiered targets, editable status and priority.
- **Settings** — what the running API can actually do, and how much free tier
  is left this month.

The browser never holds the API token. Every call goes through a Next.js
route handler that attaches it server-side.

## How the pieces work

### Ingest — six shapes into one
`api/app/ingest/sources.py`. Greenhouse, Lever, Ashby, SmartRecruiters,
Workable and JSearch each return different JSON; one adapter per source maps
them to `{source, company, title, location, url, jd_text}`. Each fetcher is
individually wrapped, so a board that 404s logs a warning and the run
continues. SmartRecruiters filters on title *before* fetching descriptions,
because its list endpoint doesn't include them.

### Dedup — content hash, not URL
`sha256("company|title|location".lower())` on a unique index. URL and
description are excluded on purpose: the same role appears on multiple boards
with different URLs, so hashing those would defeat deduplication entirely.
`session.flush()` after insert catches duplicates within a single batch.

### Score — cheap filter, then expensive judge
A keyword pre-filter on title and location removes the obviously irrelevant
for free. Only survivors reach Gemini, one JD per call, 6s apart to stay
inside the rate limit. `responseMimeType: application/json` plus a try/except
plus value clamping means a bad response can't corrupt a row — the job stays
unscored and retries tomorrow.

### Sourcing — free tiers, spent carefully
`api/app/sourcing/`. Apollo's people-search costs **0 credits**, so searching
is free; only revealing an email costs one of the 75 monthly credits. PDL adds
profile depth for personalization but masks emails on its free plan. A local
ledger (`provider_usage`) refuses calls that would exceed a budget, because
finding out via a 402 mid-run is worse.

### The hook — the part that makes it work
`api/app/outreach/hooks.py`. Given the opening, the person's profile and your
resume, the model writes the one line that proves the message was written to
*them*. It must also return the fact that line rests on. No fact, no draft.

### Send — approve, then one click
`api/app/gmail.py`. OAuth2 with `gmail.send` scope only — the token cannot
read your mail. The queue enforces draft → approved → sent, the daily cap is
checked on every send, and a failed send marks the draft without consuming
budget. Sending stamps `date_sent`, which is what puts the contact into the
follow-up queue five days later.

## API

| Method | Route | What it does |
|---|---|---|
| POST | `/pipeline/run?autopilot=` | the full daily run |
| POST | `/ingest` · `/score` · `/digest` | individual stages |
| GET | `/jobs` · PATCH `/jobs/{id}` | browse and move the pipeline |
| GET | `/meta` | capability report — what's configured |
| GET | `/sourcing/providers` | free-tier budgets remaining |
| GET | `/sourcing/search` | find people at a company (**free**) |
| POST | `/sourcing/import` | save a person as a contact (spends a credit) |
| POST | `/autopilot/job/{id}` | source → hook → draft → queue, one opening |
| POST | `/autopilot/daily` | same, across today's best openings |
| GET | `/outreach/queue` | drafts waiting on you |
| POST | `/outreach/approve/{id}` | mark fit to send |
| POST | `/outreach/send/{id}?approve=` | send via Gmail |
| GET | `/outreach/send-budget` | sends left today |
| GET | `/outreach/followups-due` · `/outreach/stats` | discipline and reply rate |
| GET | `/export/tracker.xlsx` | 4-tab styled workbook from the live DB |
| GET | `/gmail/oauth/start` · `/callback` | one-time Gmail linking |

Full interactive docs at `/docs`.

## Deploy — all free tier

```bash
cp deploy/env.deploy.example deploy/env.deploy   # fill it in
./deploy/deploy.sh                               # Cloud Run + Cloud Scheduler
cd web && npx vercel --prod                      # dashboard
```

Use a **personal** Google account for the GCP project and the Gmail OAuth.

| Service | Free tier | Usage here |
|---|---|---|
| Cloud Run | 2M req, 180k vCPU-s/mo | scales to zero; a daily run is nothing |
| Cloud Scheduler | 3 jobs | uses exactly 2 |
| Supabase | 500 MB Postgres | pauses after 7 idle days — the daily cron prevents that |
| Vercel | Hobby | personal, non-commercial |
| Gemini / Telegram / Gmail | free | within the caps above |

A billing account must be attached to the GCP project even for the free tier.
Set a $1 budget alert if that makes you nervous.

## Schema changes

Still no Alembic, but `ensure_columns()` now runs on startup: it diffs each
mapped table against the live schema and issues `ADD COLUMN` for anything
missing, on both SQLite and Postgres. It only ever adds nullable columns, so
it cannot destroy data. Type changes and drops still need hands.

## Tests

```bash
cd api && .venv/bin/python -m pytest tests/ -q     # 71 passed, 1 skipped
cd web && npm run build                            # type-checks the dashboard
```

Covers dedup, the ingest parsers (`httpx.MockTransport`), drafter structure
and hook enforcement, follow-up date logic, the reply-rate alarm, xlsx
structure and formulas, the sourcing adapters and budget ledger, the full
autopilot chain with providers and LLM stubbed, bearer auth, Gmail message
construction, and the approve→send gate including the daily cap. The skip is
a LibreOffice recalc test that runs only if `soffice` is installed.

## Roadmap

- [ ] Telegram inline buttons to approve a draft from your phone
- [ ] Move `/score` onto Cloud Tasks so it stops blocking a request
- [ ] A labelled eval set for scoring, so prompt changes can be measured
- [ ] Reply detection via Gmail watch → auto-advance contact status
