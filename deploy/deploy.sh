#!/usr/bin/env bash
# Deploy JobPilot's API to Cloud Run and wire up Cloud Scheduler.
#
# Everything here fits inside Google Cloud's always-free tier:
#   Cloud Run       2M requests + 180k vCPU-s + 360k GiB-s per month
#   Cloud Scheduler 3 jobs free per billing account — this uses exactly 2
#   Artifact Reg.   0.5 GB storage free
#   Cloud Build     120 build-minutes/day free
#
# A billing account must still be attached (Google requires one even for the
# free tier). Set a $1 budget alert if that makes you nervous.
#
# Usage:
#   cp deploy/env.deploy.example deploy/env.deploy   # fill it in
#   ./deploy/deploy.sh
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${HERE}/env.deploy"
[[ -f "$ENV_FILE" ]] || { echo "missing $ENV_FILE — copy env.deploy.example and fill it in"; exit 1; }
# shellcheck disable=SC1090
set -a; source "$ENV_FILE"; set +a

: "${GCP_PROJECT:?set GCP_PROJECT in deploy/env.deploy}"
: "${DATABASE_URL:?set DATABASE_URL (Supabase session-pooler URI)}"
: "${API_TOKEN:?set API_TOKEN — generate with: openssl rand -hex 32}"
: "${GEMINI_API_KEY:?set GEMINI_API_KEY}"

REGION="${REGION:-asia-south1}"
SERVICE="${SERVICE:-jobpilot-api}"

# --- keep this off the work account -------------------------------------
# This machine is signed in to a work Google account and two work service
# accounts. Deploying a personal side project onto an employer's billing is
# the kind of mistake that is embarrassing at best, so it is refused rather
# than warned about. Set BLOCKED_ACCOUNT_DOMAINS in env.deploy to adjust.
#
# gcloud has no per-directory config the way git does, but named
# configurations are the equivalent: GCLOUD_CONFIG makes every command below
# run under an isolated profile, leaving the machine's active account alone.
BLOCKED_ACCOUNT_DOMAINS="${BLOCKED_ACCOUNT_DOMAINS:-quantacus.ai}"
if [[ -n "${GCLOUD_CONFIG:-}" ]]; then
  export CLOUDSDK_ACTIVE_CONFIG_NAME="$GCLOUD_CONFIG"
  gcloud config configurations describe "$GCLOUD_CONFIG" >/dev/null 2>&1 || {
    echo "gcloud configuration '${GCLOUD_CONFIG}' does not exist. Create it with:"
    echo "  CLOUDSDK_ACTIVE_CONFIG_NAME=${GCLOUD_CONFIG} gcloud config configurations create ${GCLOUD_CONFIG}"
    echo "  CLOUDSDK_ACTIVE_CONFIG_NAME=${GCLOUD_CONFIG} gcloud auth login"
    exit 1
  }
fi

ACTIVE_ACCOUNT="$(gcloud config get-value account 2>/dev/null)"
for domain in ${BLOCKED_ACCOUNT_DOMAINS//,/ }; do
  if [[ "$ACTIVE_ACCOUNT" == *"@${domain}" ]]; then
    cat <<EOF
REFUSING TO DEPLOY.

The active gcloud account is:   ${ACTIVE_ACCOUNT}
which belongs to a blocked domain (${domain}).

JobPilot is a personal project and must not be deployed onto work billing.
Use an isolated gcloud configuration so your machine's active account is
never changed:

  export GCLOUD_CONFIG=jobpilot
  CLOUDSDK_ACTIVE_CONFIG_NAME=jobpilot gcloud config configurations create jobpilot
  CLOUDSDK_ACTIVE_CONFIG_NAME=jobpilot gcloud auth login      # personal account
  ./deploy/deploy.sh

EOF
    exit 1
  fi
done
echo "==> deploying as ${ACTIVE_ACCOUNT}"

echo "==> project ${GCP_PROJECT}, region ${REGION}, service ${SERVICE}"
gcloud config set project "$GCP_PROJECT" >/dev/null

echo "==> enabling APIs (idempotent)"
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  cloudscheduler.googleapis.com \
  artifactregistry.googleapis.com \
  gmail.googleapis.com >/dev/null

# Env vars are passed with ^@^ as the delimiter because several values
# (DATABASE_URL, ALLOWED_ORIGINS) legitimately contain commas.
ENV_VARS="^@^DATABASE_URL=${DATABASE_URL}"
ENV_VARS="${ENV_VARS}@API_TOKEN=${API_TOKEN}"
ENV_VARS="${ENV_VARS}@REQUIRE_AUTH=true"
ENV_VARS="${ENV_VARS}@GEMINI_API_KEY=${GEMINI_API_KEY}"
ENV_VARS="${ENV_VARS}@GEMINI_MODEL=${GEMINI_MODEL:-gemini-3.1-flash-lite}"
ENV_VARS="${ENV_VARS}@DRAFT_MODEL=${DRAFT_MODEL:-gemini-3.5-flash}"
ENV_VARS="${ENV_VARS}@TELEGRAM_BOT_TOKEN=${TELEGRAM_BOT_TOKEN:-}"
ENV_VARS="${ENV_VARS}@TELEGRAM_CHAT_ID=${TELEGRAM_CHAT_ID:-}"
ENV_VARS="${ENV_VARS}@RAPIDAPI_KEY=${RAPIDAPI_KEY:-}"
# Hunter is the provider that actually works on a free tier; without it the
# deployed service can find jobs but nobody to write to. Apollo and PDL stay
# for anyone on a paid plan.
ENV_VARS="${ENV_VARS}@HUNTER_API_KEY=${HUNTER_API_KEY:-}"
ENV_VARS="${ENV_VARS}@HUNTER_MONTHLY_LOOKUPS=${HUNTER_MONTHLY_LOOKUPS:-50}"
ENV_VARS="${ENV_VARS}@APOLLO_API_KEY=${APOLLO_API_KEY:-}"
ENV_VARS="${ENV_VARS}@PDL_API_KEY=${PDL_API_KEY:-}"
ENV_VARS="${ENV_VARS}@ADZUNA_APP_ID=${ADZUNA_APP_ID:-}"
ENV_VARS="${ENV_VARS}@ADZUNA_APP_KEY=${ADZUNA_APP_KEY:-}"
ENV_VARS="${ENV_VARS}@MAX_JOB_AGE_DAYS=${MAX_JOB_AGE_DAYS:-30}"
ENV_VARS="${ENV_VARS}@GOOGLE_CLIENT_ID=${GOOGLE_CLIENT_ID:-}"
ENV_VARS="${ENV_VARS}@GOOGLE_CLIENT_SECRET=${GOOGLE_CLIENT_SECRET:-}"
ENV_VARS="${ENV_VARS}@GOOGLE_REFRESH_TOKEN=${GOOGLE_REFRESH_TOKEN:-}"
ENV_VARS="${ENV_VARS}@GMAIL_SENDER=${GMAIL_SENDER:-}"
ENV_VARS="${ENV_VARS}@GMAIL_SENDER_NAME=${GMAIL_SENDER_NAME:-}"
ENV_VARS="${ENV_VARS}@ALLOWED_ORIGINS=${ALLOWED_ORIGINS:-http://localhost:3000}"

echo "==> deploying from source (Cloud Build builds the Dockerfile in api/)"
# --allow-unauthenticated puts IAM out of the way; the service still refuses
# every request without our own bearer token (REQUIRE_AUTH=true above), which
# is what lets Vercel and Scheduler call it with a plain header.
gcloud run deploy "$SERVICE" \
  --source ./api \
  --region "$REGION" \
  --platform managed \
  --allow-unauthenticated \
  --memory 512Mi \
  --cpu 1 \
  --min-instances 0 \
  --max-instances 2 \
  --concurrency 10 \
  --timeout 900 \
  --set-env-vars "$ENV_VARS"

URL="$(gcloud run services describe "$SERVICE" --region "$REGION" --format='value(status.url)')"
echo "==> live at ${URL}"
curl -fsS "${URL}/health" && echo

schedule_job() {
  local name="$1" cron="$2" path="$3"
  if gcloud scheduler jobs describe "$name" --location "$REGION" >/dev/null 2>&1; then
    echo "==> updating scheduler job ${name}"
    gcloud scheduler jobs update http "$name" --location "$REGION" \
      --schedule "$cron" --time-zone "Asia/Kolkata" \
      --uri "${URL}${path}" --http-method POST \
      --update-headers "Authorization=Bearer ${API_TOKEN}" \
      --attempt-deadline 1800s
  else
    echo "==> creating scheduler job ${name}"
    gcloud scheduler jobs create http "$name" --location "$REGION" \
      --schedule "$cron" --time-zone "Asia/Kolkata" \
      --uri "${URL}${path}" --http-method POST \
      --headers "Authorization=Bearer ${API_TOKEN}" \
      --attempt-deadline 1800s
  fi
}

# Exactly two jobs — the free tier allows three.
schedule_job jobpilot-daily  "0 8 * * *" "/pipeline/run?autopilot=true"
schedule_job jobpilot-weekly "0 9 * * 1" "/outreach/weekly-review"

cat <<EOF

Done.

  API            ${URL}
  Daily  08:00   /pipeline/run?autopilot=true
  Weekly Mon 09  /outreach/weekly-review

Next:
  1. Deploy the dashboard:
       cd web && npx vercel --prod
     then set these in Vercel's project settings (both server-side only):
       JOBPILOT_API_URL=${URL}
       JOBPILOT_API_TOKEN=${API_TOKEN}
  2. Add your Vercel URL to ALLOWED_ORIGINS here and re-run this script.
  3. Link Gmail: open ${URL}/gmail/oauth/start, approve, then put the
     returned refresh_token in deploy/env.deploy and re-run.
EOF
