"""Automatic hook generation.

The hook is the one line that proves a message was written to a person rather
than to a list. Until now it was typed by hand, and the drafter refused to
work without one — correct, but it was also the slowest step in the day.

This closes that loop: given the contact's profile, their company, and the
specific opening, an LLM writes the hook. The important constraint is that it
must be *grounded* — the prompt forces the model to also return the concrete
fact it built the line from, and anything that can't cite a fact is rejected
rather than smoothed over. A hallucinated hook is worse than no hook: it is a
message that confidently tells a stranger something untrue about themselves.
"""
import json
import logging

from .. import config, llm

log = logging.getLogger("jobpilot.hooks")

PROMPT = """\
You write the single opening line of a cold email — the "hook". The hook's job \
is to prove to the recipient that this message was written for them \
specifically, by referencing something concrete and verifiable about their \
work, their team, or the role they are hiring for.

Rules:
- ONE sentence. Under 30 words.
- It MUST rest on a specific fact present in the CONTACT PROFILE, the OPENING, \
or the COMPANY block below. Never invent a blog post, a talk, a tweet, a \
tenure or a project that is not in the data you were given.
- A concrete detail from the OPENING counts as grounding. The role their team \
is hiring for, and what the job description actually asks for, are verifiable \
facts about their work — quoting one is specific, not generic. Most contacts \
sourced from an email provider carry only a name and a job title, so the \
opening will often be the only solid material available; that is enough, and \
you should use it rather than returning grounded=false.
- Only return grounded=false when there is genuinely nothing concrete: no \
opening, no company detail, and nothing but a bare name.
- Reference THEM, not yourself. No pitch, no ask, no "I'm reaching out".
- No flattery ("impressive work", "big fan"). No buzzwords.
- Natural Indian English, warm and direct.
- If the data is too thin to say anything specific and true, return \
grounded=false and leave hook empty. That is a correct answer, not a failure.

Return ONLY this JSON object:
{"hook": "...", "basis": "the exact fact from the data this rests on", \
"grounded": true}
"""


#: Set when the last generate_hook() failure was the API rather than the
#: data. The caller surfaces a different message for each, because "profile
#: too thin" and "Gemini is down" need opposite responses.
_LAST_FAILURE_TRANSPORT = False


def last_failure_was_transport() -> bool:
    return _LAST_FAILURE_TRANSPORT


def _truthy(value) -> bool:
    return value is True or str(value).strip().lower() in {"true", "1", "yes"}


def build_prompt(profile: dict, contact: dict, company: dict,
                 job: dict | None = None) -> str:
    parts = [
        PROMPT,
        ("CANDIDATE (the sender — context only, the hook is NOT about them):\n"
         f"{json.dumps({k: profile.get(k) for k in ('current_role', 'skills', 'highlights')}, indent=1)}"),
        ("CONTACT:\n"
         f"Name: {contact.get('first_name', '')}\n"
         f"Title: {contact.get('role_title') or contact.get('title', '')}\n"
         f"Headline: {contact.get('headline', '')}\n"
         f"Profile data: {json.dumps(contact.get('profile') or {}, indent=1, default=str)}"),
        ("COMPANY:\n"
         f"Name: {company.get('name', '')}\n"
         f"What they are: {company.get('tier_label', '')}, {company.get('hq_location', '')}\n"
         f"Why the candidate targets them: {company.get('why_target', '')}"),
    ]
    if job:
        parts.append(
            "OPENING THEY ARE HIRING FOR (strongest hook material — prefer it):\n"
            f"Title: {job.get('title', '')}\n"
            f"Location: {job.get('location', '')}\n"
            f"Description: {(job.get('jd_text') or '')[:2500]}"
        )
    return "\n\n".join(parts)


def generate_hook(profile: dict, contact: dict, company: dict,
                  job: dict | None = None) -> dict | None:
    """Returns {"hook", "basis"} or None if nothing truthful could be said."""
    if not config.GEMINI_API_KEY:
        log.error("GEMINI_API_KEY not set — cannot generate hook")
        return None
    global _LAST_FAILURE_TRANSPORT
    _LAST_FAILURE_TRANSPORT = False
    try:
        # Lower than the drafter: a hook is a factual claim about someone,
        # so wandering is a correctness bug, not a style choice.
        text = llm.extract_text(llm.generate(
            config.DRAFT_MODEL, build_prompt(profile, contact, company, job),
            temperature=0.4))
        if text is None:
            _LAST_FAILURE_TRANSPORT = True
            log.warning("hook: no response from the model for %s",
                        contact.get("first_name"))
            return None
        data = json.loads(text)
    except Exception as e:  # noqa: BLE001 — a failed hook must not 500 the chain
        _LAST_FAILURE_TRANSPORT = True
        log.warning("hook generation failed for %s: %s", contact.get("first_name"), e)
        return None

    hook = str(data.get("hook") or "").strip()
    basis = str(data.get("basis") or "").strip()
    if not _truthy(data.get("grounded")) or not hook:
        log.info("no grounded hook available for %s — profile too thin",
                 contact.get("first_name"))
        return None
    if len(hook.split()) > 45:
        log.warning("hook for %s is long (%d words) — review it",
                    contact.get("first_name"), len(hook.split()))
    return {"hook": hook, "basis": basis}
