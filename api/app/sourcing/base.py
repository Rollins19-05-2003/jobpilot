"""Provider-agnostic shapes for people sourcing.

Same trick the ingest layer plays on job boards: every provider returns a
different JSON, each adapter normalises it to one dataclass, and nothing
downstream knows which provider it came from. Adding a provider later is one
file plus one registry line.

Why there is no LinkedIn scraper here: LinkedIn sued Proxycurl — the largest
commercial LinkedIn data API — and it shut down in 2025. Scraping with your
own account risks the account your job search runs on. Licensed providers
return the same fields for cents, so the trade is not close.
"""
import re

from dataclasses import dataclass, field

# Title keyword -> persona. First match wins, so order matters: "head of
# talent" must beat "head of" patterns in the eng_manager list.
PERSONA_HINTS: list[tuple[tuple[str, ...], str]] = [
    (("talent acquisition", "head of talent", "talent partner", "talent lead"), "ta"),
    (("recruiter", "recruiting", "sourcer", "staffing"), "recruiter"),
    (("engineering manager", "director of engineering", "head of engineering",
      "vp engineering", "vp of engineering", "vice president of engineering",
      "director, engineering", "senior engineering manager",
      "head of software", "head of platform", "head of technology",
      "head of product engineering", "chief technology", "cto",
      "principal engineer", "staff engineer", "tech lead", "team lead"),
     "eng_manager"),
]

#: Fallback signal. A title we do not recognise but which is clearly technical
#: belongs to an engineer, not a recruiter.
TECHNICAL_WORDS = ("engineer", "engineering", "developer", "software",
                   "technology", "technical", "architect", "programmer",
                   "sre", "devops", "infrastructure", "platform", "data")


#: Needles short enough to appear inside unrelated words. "cto" is the one
#: that bit: it is a substring of "dire(cto)r", so every Director in the
#: company was being classified as an engineering leader.
_WORD_NEEDLES = {"cto", "sre", "vp", "ta", "it", "qa", "ai", "ml"}


def _norm(title: str) -> str:
    """Lowercase, punctuation to spaces, padded — so word matching works."""
    return " " + re.sub(r"[^a-z0-9+#]+", " ", (title or "").lower()).strip() + " "


def _hit(needle: str, text: str) -> bool:
    return f" {needle} " in text if needle in _WORD_NEEDLES else needle in text


#: Functions that are not worth a cold email about an engineering opening.
#: Hunter returns whoever it has for a domain, which at a large company is
#: mostly comms, marketing and sales — people who cannot help and will
#: remember being asked.
OFF_TARGET_WORDS = (
    "communication", "marketing", "public relations", "press", "brand",
    "sales", "account executive", "business development", "revenue",
    "customer success", "support", "finance", "accounting", "legal",
    "counsel", "procurement", "facilities", "office manager", "executive assistant",
    "design", "content", "social media", "partnerships", "investor",
)


def infer_persona(title: str) -> str:
    """Map a job title to the template we will write them.

    Getting this wrong is not cosmetic: persona picks the template, and
    Template A pitches credentials at a recruiter while Template B asks an
    engineer for advice. A live Hunter search returned "Head of Software" and
    "Vice President of Engineering", and the old fallback labelled both
    "recruiter" — which would have sent a VP a please-forward-my-CV email.
    """
    t = _norm(title)
    for needles, persona in PERSONA_HINTS:
        if any(_hit(n, t) for n in needles):
            return persona
    # Unrecognised but technical -> treat as an engineer. Asking an engineer
    # for advice reads fine either way; pitching a VP like a recruiter does not.
    if any(_hit(w, t) for w in TECHNICAL_WORDS):
        return "eng_manager"
    return "recruiter"


def is_worth_contacting(title: str) -> bool:
    """Would a cold note about an engineering role make sense to this person?

    Better to surface nobody than the Head of Communications. An irrelevant
    cold email is not a neutral outcome — it burns the one impression you
    get at that company, and it burns a sourcing credit to do it.
    """
    t = _norm(title)
    if not t.strip():
        return False
    if any(_hit(w, t) for w in OFF_TARGET_WORDS):
        return False
    recruiting = any(_hit(w, t) for w in
                     ("recruit", "talent", "sourcer", "staffing", "people ops", "hr"))
    technical = any(_hit(w, t) for w in TECHNICAL_WORDS)
    leadership = any(_hit(w, t) for w in ("founder", "co founder", "cofounder", "cto"))
    return recruiting or technical or leadership


@dataclass
class SourcedPerson:
    """One human found at a target company, normalised across providers."""

    provider: str = "manual"
    provider_id: str = ""
    first_name: str = ""
    last_name: str = ""
    title: str = ""
    headline: str = ""
    linkedin_url: str = ""
    email: str = ""
    email_status: str = "unavailable"   # verified | guessed | unavailable
    company_name: str = ""
    location: str = ""
    # Everything the LLM might use to write a specific first line: recent
    # roles, tenure, seniority, skills. Kept raw-ish but trimmed.
    profile: dict = field(default_factory=dict)

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def persona(self) -> str:
        return infer_persona(self.title or self.headline)

    @property
    def has_email(self) -> bool:
        return bool(self.email) and "@" in self.email

    def as_dict(self) -> dict:
        return {
            "provider": self.provider,
            "provider_id": self.provider_id,
            "first_name": self.first_name,
            "last_name": self.last_name,
            "full_name": self.full_name,
            "title": self.title,
            "headline": self.headline,
            "linkedin_url": self.linkedin_url,
            "email": self.email,
            "email_status": self.email_status,
            "company_name": self.company_name,
            "location": self.location,
            "persona": self.persona,
            "has_email": self.has_email,
            "profile": self.profile,
        }


class PeopleProvider:
    """Base class. Subclasses override what they can actually do."""

    name = "base"
    #: credits charged per enrich() call, deducted from the monthly budget
    enrich_cost = 1
    #: True when search() is free (Apollo), False when the provider bills per
    #: result returned (Hunter). The registry over-fetches from free providers
    #: to get a better ranking pool; doing that to a billed one would quietly
    #: burn four times the credits per company.
    search_is_free = True

    def available(self) -> bool:
        return False

    def search(self, *, company_name: str, domain: str, titles: list[str],
               limit: int, session) -> list[SourcedPerson]:
        return []

    def enrich(self, person: SourcedPerson, *, session) -> SourcedPerson:
        """Fill in email and/or profile depth. Returns the person either way."""
        return person


def trim_profile(raw: dict, keys: tuple[str, ...], max_chars: int = 4000) -> dict:
    """Keep only useful keys and cap the size — this goes into an LLM prompt."""
    out: dict = {}
    for k in keys:
        v = raw.get(k)
        if v in (None, "", [], {}):
            continue
        out[k] = v
    # Cheap guard against a provider returning a huge nested blob.
    import json
    if len(json.dumps(out, default=str)) > max_chars:
        for k in list(out)[::-1]:
            out.pop(k)
            if len(json.dumps(out, default=str)) <= max_chars:
                break
    return out
