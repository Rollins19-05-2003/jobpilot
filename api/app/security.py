"""Bearer-token auth.

A single-user tool does not need OAuth, sessions or a user table — it needs
one secret that only the dashboard's server side knows. The Next.js app keeps
API_TOKEN in a server-only env var and proxies every browser request, so the
token never reaches a browser.

Auth is OFF when API_TOKEN is empty, which keeps `docker compose up` and the
test suite frictionless. Set REQUIRE_AUTH=true in any deployed environment:
main.py refuses to start if that flag is on and no token is configured, so a
misconfigured deploy fails loudly instead of serving your pipeline to the world.
"""
import hmac
import logging

from fastapi import Header, HTTPException

from . import config

log = logging.getLogger("jobpilot.security")

# Endpoints that must stay reachable without a token: health for Cloud Run's
# probes, and the OAuth callback (Google arrives with a code, not our token).
PUBLIC_PATHS = {"/health", "/docs", "/openapi.json", "/redoc", "/gmail/oauth/callback"}


def auth_enabled() -> bool:
    return bool(config.API_TOKEN)


def verify_token(authorization: str | None = Header(default=None)) -> None:
    """FastAPI dependency. No-op when no token is configured."""
    if not auth_enabled():
        return
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "missing bearer token")
    supplied = authorization.split(" ", 1)[1].strip()
    # compare_digest, not ==, so a wrong token can't be recovered by timing.
    if not hmac.compare_digest(supplied, config.API_TOKEN):
        raise HTTPException(403, "invalid token")


def startup_check() -> None:
    """Fail fast rather than deploy an open API."""
    if config.REQUIRE_AUTH and not config.API_TOKEN:
        raise RuntimeError(
            "REQUIRE_AUTH=true but API_TOKEN is empty — refusing to start an "
            "unauthenticated API. Generate one with: openssl rand -hex 32"
        )
    if not auth_enabled():
        log.warning("API_TOKEN unset — auth disabled. Safe on localhost only.")
