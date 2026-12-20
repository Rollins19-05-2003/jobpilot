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
| **Sourcing** | Hunter.io free tier, budget-tracked per credit |
| **Boards** | 31 ATS boards, each probed live before being added |
| **Send** | Gmail API, `gmail.send` scope only, human-approved, capped |
| **Schedule** | Cloud Scheduler (2 of 3 free jobs) · n8n still works locally |
| **Tests** | 139 passing |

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
- **It does not scrape LinkedIn or Naukri.** Neither has a public jobs API,
  and LinkedIn sued Proxycurl — the largest commercial LinkedIn data API —
  which shut down in 2025. Scraping with your own account risks the account
  your job search depends on. Both are reached through official aggregators
  instead: JSearch for LinkedIn/Indeed, Adzuna for Naukri and the Indian
  boards. There is no connection-request or auto-DM feature and there will
  not be one — that is browser automation against a ToS, and a ban would cost
  more than the tool is worth.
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
| `HUNTER_API_KEY` | [hunter.io](https://hunter.io) → Dashboard → API | 50 credits/mo | **autopilot can't find anyone to email** |
| `PDL_API_KEY` | dashboard.peopledatalabs.com | 100/mo, emails masked | thinner personalization |
| `GOOGLE_*` | Cloud Console → Gmail API | free | drafts queue but can't send |
| `RAPIDAPI_KEY` | rapidapi.com → JSearch | ~200 req/mo | no LinkedIn/Indeed coverage |
| ~~`ADZUNA_APP_ID`~~ | developer.adzuna.com | **25 calls then card required** | nothing — JSearch covers it |

## The dashboard

- **Today** — counts, pipeline buttons, best open roles, what's waiting on you.
- **Jobs** — every opening with its score, matched skills and gaps. *Find
  contacts & draft* runs autopilot for that one role.
- **Outreach** — the queue. Edit any draft inline, then **Approve & send**.
  Shows how many sends the daily cap has left.
- **Companies** — the 50 tiered targets, editable status and priority.
- **Settings** — what the running API can actually do, and how much free tier
  is left this month.

### Signing in

The dashboard is private: one password, set as `AUTH_PASSWORD`, checked in
`web/middleware.ts` before any page or proxy route runs.

The middleware guards `/api/*` as well as the pages, and that is the whole
point. The browser never holds the API bearer token — a Next.js route handler
attaches it server-side — so protecting only the pages would have left the
proxy answering with the entire database to anyone who knew the URL. The
bearer secured the API from the internet; nothing secured the proxy.

A correct password mints an HttpOnly, Secure, SameSite=Lax cookie holding
nothing but an expiry and an HMAC over it, valid 30 days. There is no session
store to keep. `AUTH_SECRET` signs it; set it to its own value and rotating it
is how you revoke every outstanding session at once. Leave it unset and it
falls back to the password, which makes a password change do the same thing.

There is no server-side session store, so signing out only clears the cookie
in that browser — the token itself stays valid until it expires. Rotating
`AUTH_SECRET` is the only way to kill a token you cannot reach.

Auth is optional for local `npm run dev` — the same convenience the API makes
with `API_TOKEN` — but mandatory once deployed: Vercel sets `VERCEL=1`, and a
hosted instance with no password returns 503 rather than quietly serving the
dashboard to the internet.

> Next.js inlines `process.env` into the Edge bundle at **build** time, so
> changing `AUTH_PASSWORD` in the Vercel dashboard needs a redeploy to take
> effect. Editing the variable alone will not change who can log in.

## How the pieces work

### Ingest — seven shapes into one
`api/app/ingest/sources.py`. Greenhouse, Lever, Ashby, SmartRecruiters,
Workable, JSearch and Adzuna each return different JSON; one adapter per
source maps them to `{source, company, title, location, url, jd_text,
posted_at}`. Each fetcher is individually wrapped, so a board that 404s logs
a warning and the run continues. SmartRecruiters filters on title *before*
fetching descriptions (its list endpoint omits them) and pages past the
100-row cap, which was silently truncating Swiggy and Freshworks.

### Relevance — why "remote" was the bug
The naive filter matched the substring `remote`, which at a US company means
*remote within the US*. Measured against live boards it returned 454 jobs of
which only 222 could actually hire from India. A blocklist of foreign region
names leaked badly — `Remote US`, `Remote - Estonia` and `Remote, AMER` all
slid past a 48-entry one. So the test is inverted: strip the word `remote`
and the posting passes only if nothing meaningful remains, or what remains is
an explicitly global token. Seniority is filtered here too rather than left
to the scorer, because a Staff role wants 8-12 years and would burn free-tier
quota to be rejected every single day.

### Recency — the employer's date, not ours
`posted_at` is the publication date the board reports (`first_published` on
Greenhouse, `createdAt` epoch-millis on Lever, `publishedAt` on Ashby).
Without it "recent" would mean "recently crawled", and a six-month-old
listing would look brand new on its first crawl. Anything older than
`MAX_JOB_AGE_DAYS` is dropped at ingest, and the scoring budget goes to the
freshest rows first. A date that fails to parse counts as unknown, not stale.

### Picking the boards
`profile/targets.json` is not a wishlist — every slug in it responded live.
210 global and 645 India-company/ATS combinations were probed; boards that
passed the title filter in volume but returned zero India-located roles were
dropped, since each costs a multi-megabyte round trip on every run. That
sweep is also what turned up SmartRecruiters as the ATS Indian companies
actually concentrate on, and Paytm on Lever as the largest India board.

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
`api/app/sourcing/`. **Hunter.io** is the provider that works: its free tier
includes API access, 50 credits a month, and returns full work addresses with
names, titles, seniority and the company's email pattern.

Two providers were tried and rejected, which is worth recording so nobody
re-litigates it. **Apollo** was the original design — its people-search used
to cost 0 credits — but `mixed_people/api_search` and `people/match` are now
excluded from the Free plan and return 403 even with a master key. **People
Data Labs** is genuinely free but obfuscates email, phone and address below
Pro, so it can deepen a profile and never supply an address. Both adapters
are kept behind the same interface for anyone on a paid plan.

Hunter's cost model is inverted from Apollo's and the code reflects it:
Apollo billed per person enriched, Hunter bills **per email returned by the
search**. So `search_is_free = False`, the remaining budget is read before
the call and used to cap `limit`, and the ledger is charged for what came
back rather than what was asked for. The registry over-fetches 4× from free
providers to give ranking a real pool, and asks a billed provider for exactly
what's needed — over-fetching Hunter would spend four credits to keep one.

A local ledger (`provider_usage`) refuses calls that would exceed the monthly
budget, because finding out via a 402 mid-run is worse.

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

## Deploy — all free tier, no card

Google Cloud wants a billing account attached before it will run anything,
even inside the free tier. This path avoids that entirely: nothing here asks
for a card.

| Piece | Runs on | Free tier | Why this one |
|---|---|---|---|
| API | Vercel Functions | Hobby, 300s max | the request path is short; only the pipeline is slow |
| Dashboard | Vercel | Hobby, personal | same project, same region |
| Database | Supabase Postgres | 500 MB | pauses after 7 idle days — the daily cron prevents that |
| Daily pipeline | GitHub Actions | free on public repos | scoring takes ~14 min, which no serverless function allows |
| Gemini / Telegram / Hunter | — | free | within the caps in Settings |

```bash
cd api && npx vercel --prod        # API
cd web && npx vercel --prod        # dashboard
```

Two things are easy to get wrong:

- **Use the session pooler, not the direct database host.** Supabase's
  `db.<ref>.supabase.co` has no A record — it is IPv6-only, and neither Vercel
  nor GitHub Actions has IPv6. It works locally and times out in production.
- **Scheduled workflows only run from the default branch.** `pipeline.yml`
  sitting on a feature branch is invisible to GitHub; the cron is dead until
  it lands on `main`.

Functions are pinned to `bom1` so they sit beside the database rather than in
Vercel's default US region.

`deploy/deploy.sh` still deploys the older Cloud Run topology if you want it;
it refuses to run from a work Google account.

## Schema changes

Still no Alembic, but `ensure_columns()` now runs on startup: it diffs each
mapped table against the live schema and issues `ADD COLUMN` for anything
missing, on both SQLite and Postgres. It only ever adds nullable columns, so
it cannot destroy data. Type changes and drops still need hands.

## Tests

```bash
cd api && .venv/bin/python -m pytest tests/ -q     # 139 passed, 1 skipped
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
