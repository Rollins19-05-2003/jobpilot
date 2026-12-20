"""Gmail send via OAuth2 — the only code in JobPilot that can emit an email.

Deliberate properties:

* **Scope is gmail.send only.** The token cannot read your inbox, cannot
  delete anything, and cannot touch drafts. If it leaks, the blast radius is
  "someone can send mail as me", not "someone can read my mail".
* **Nothing sends without an explicit approve call.** This module exposes
  send(); the router refuses to call it for any draft not in `approved`.
* **A hard daily cap** lives in the DB, not the UI, so no client can talk its
  way past it. Cold email at volume is how a sending address gets classified
  as spam; ten a day from a real inbox is how it doesn't.

Getting the refresh token (once):
  1. Google Cloud Console -> APIs & Services -> OAuth consent screen
     (External, add yourself as a test user), enable the Gmail API.
  2. Create an OAuth client ID of type "Web application" with redirect URI
     http://localhost:8000/gmail/oauth/callback
  3. Put the client id/secret in .env, start the API, open /gmail/oauth/start,
     approve, and copy the refresh token it prints into GOOGLE_REFRESH_TOKEN.
"""
import base64
import logging
import time
from email.message import EmailMessage
from email.utils import formataddr

import httpx

from . import config

log = logging.getLogger("jobpilot.gmail")

SCOPE = "https://www.googleapis.com/auth/gmail.send"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"

# Access tokens last an hour; cache in-process and refresh a minute early.
_token_cache: dict = {"value": "", "expires_at": 0.0}


def configured() -> bool:
    return bool(config.GOOGLE_CLIENT_ID and config.GOOGLE_CLIENT_SECRET
                and config.GOOGLE_REFRESH_TOKEN and config.GMAIL_SENDER)


def consent_url(redirect_uri: str) -> str:
    from urllib.parse import urlencode
    return AUTH_URL + "?" + urlencode({
        "client_id": config.GOOGLE_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        # Without this Google only returns a refresh token on the very first
        # consent, which makes re-running setup silently useless.
        "prompt": "consent",
    })


def exchange_code(code: str, redirect_uri: str) -> dict:
    r = httpx.post(config.GOOGLE_TOKEN_URL, data={
        "code": code,
        "client_id": config.GOOGLE_CLIENT_ID,
        "client_secret": config.GOOGLE_CLIENT_SECRET,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }, timeout=30)
    r.raise_for_status()
    return r.json()


def access_token() -> str:
    """Refresh-token grant, cached until shortly before expiry."""
    now = time.time()
    if _token_cache["value"] and now < _token_cache["expires_at"]:
        return _token_cache["value"]
    r = httpx.post(config.GOOGLE_TOKEN_URL, data={
        "client_id": config.GOOGLE_CLIENT_ID,
        "client_secret": config.GOOGLE_CLIENT_SECRET,
        "refresh_token": config.GOOGLE_REFRESH_TOKEN,
        "grant_type": "refresh_token",
    }, timeout=30)
    r.raise_for_status()
    payload = r.json()
    _token_cache["value"] = payload["access_token"]
    _token_cache["expires_at"] = now + float(payload.get("expires_in", 3600)) - 60
    return _token_cache["value"]


def build_message(to: str, subject: str, body: str,
                  reply_to_message_id: str = "") -> str:
    msg = EmailMessage()
    msg["To"] = to
    msg["From"] = (formataddr((config.GMAIL_SENDER_NAME, config.GMAIL_SENDER))
                   if config.GMAIL_SENDER_NAME else config.GMAIL_SENDER)
    msg["Subject"] = subject
    if reply_to_message_id:
        # Threads the follow-up under the original in the recipient's client.
        msg["In-Reply-To"] = reply_to_message_id
        msg["References"] = reply_to_message_id
    # Plain text only, by design: no HTML, no tracking pixel, no links. All
    # three hurt first-touch deliverability, and a tracking pixel on a cold
    # email to a stranger is a thing I'm not willing to ship.
    msg.set_content(body)
    return base64.urlsafe_b64encode(msg.as_bytes()).decode()


def send(to: str, subject: str, body: str,
         reply_to_message_id: str = "") -> tuple[bool, str]:
    """Returns (ok, message_id_or_error). Never raises."""
    if not configured():
        return False, ("Gmail not configured — set GOOGLE_CLIENT_ID, "
                       "GOOGLE_CLIENT_SECRET, GOOGLE_REFRESH_TOKEN, GMAIL_SENDER")
    if not to or "@" not in to:
        return False, f"invalid recipient: {to!r}"
    try:
        raw = build_message(to, subject, body, reply_to_message_id)
        r = httpx.post(
            config.GMAIL_SEND_URL,
            headers={"Authorization": f"Bearer {access_token()}",
                     "Content-Type": "application/json"},
            json={"raw": raw},
            timeout=30,
        )
        r.raise_for_status()
        message_id = (r.json() or {}).get("id", "")
        log.info("sent to %s (gmail id %s)", to, message_id)
        return True, message_id
    except Exception as e:  # noqa: BLE001 — surface as a failed draft, not a 500
        log.error("gmail send to %s failed: %s", to, e)
        return False, str(e)
