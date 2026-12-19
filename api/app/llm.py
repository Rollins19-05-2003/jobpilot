"""Shared Gemini transport with retry.

Gemini's free tier returns transient 503s under load and 429s when a
per-minute limit is touched. Both are recoverable, and both were previously
fatal: one blip meant a job stayed unscored or an email never got drafted,
silently, on a run nobody is watching at 8am.

Retries only what is actually retryable. A 400 (bad prompt) or 403 (bad key)
fails immediately — retrying those just wastes quota and delays the error.
"""
import logging
import random
import time

import httpx

from . import config

log = logging.getLogger("jobpilot.llm")

RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 3
BASE_DELAY = 2.0


def generate(model: str, prompt: str, *, temperature: float,
             timeout: float = 90.0) -> dict | None:
    """POST one prompt to Gemini, expecting JSON back. None on failure."""
    if not config.GEMINI_API_KEY:
        log.error("GEMINI_API_KEY not set")
        return None

    url = config.GEMINI_URL.format(model=model, key=config.GEMINI_API_KEY)
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": temperature,
            "responseMimeType": "application/json",
        },
    }

    last = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            r = httpx.post(url, json=body, timeout=timeout)
            if r.status_code in RETRYABLE_STATUS and attempt < MAX_ATTEMPTS:
                last = f"HTTP {r.status_code}"
                # Full jitter: several jobs in one batch must not all wake up
                # and retry in lockstep against an already-struggling API.
                delay = random.uniform(0, BASE_DELAY * (2 ** (attempt - 1)))
                log.warning("%s from Gemini (%s), retry %d/%d in %.1fs",
                            last, model, attempt, MAX_ATTEMPTS - 1, delay)
                time.sleep(delay)
                continue
            r.raise_for_status()
            return r.json()
        except httpx.TimeoutException as e:
            last = f"timeout: {e}"
            if attempt < MAX_ATTEMPTS:
                delay = random.uniform(0, BASE_DELAY * (2 ** (attempt - 1)))
                log.warning("Gemini timeout (%s), retry %d/%d in %.1fs",
                            model, attempt, MAX_ATTEMPTS - 1, delay)
                time.sleep(delay)
                continue
        except Exception as e:  # noqa: BLE001 — caller decides what a failure means
            last = str(e)
            break
    log.warning("Gemini call failed after %d attempts (%s): %s",
                attempt, model, last)
    return None


def extract_text(payload: dict | None) -> str | None:
    """Pull the model's text out of a Gemini response envelope."""
    if not payload:
        return None
    try:
        return payload["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError) as e:
        log.warning("unexpected Gemini response shape: %s", e)
        return None
