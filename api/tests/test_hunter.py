"""Hunter.io adapter.

The thing worth guarding here is the budget. Hunter bills per email
*returned*, not per call, and cannot refund — so asking for ten and keeping
three wastes seven credits of a fifty-credit month.
"""
import httpx
import pytest

from app.db import SessionLocal, usage_this_month
from app.sourcing.hunter import HunterProvider

DOMAIN_RESPONSE = {
    "data": {
        "domain": "razorpay.com",
        "organization": "Razorpay",
        "pattern": "{first}.{last}",
        "emails": [
            {"value": "priya.sharma@razorpay.com", "first_name": "Priya",
             "last_name": "Sharma", "position": "Engineering Manager",
             "department": "it", "seniority": "senior", "confidence": 94,
             "linkedin": "https://linkedin.com/in/priyasharma",
             "verification": {"status": "valid"}},
            {"value": "arjun@razorpay.com", "first_name": "Arjun",
             "last_name": "Rao", "position": "Backend Engineer",
             "department": "it", "seniority": "junior", "confidence": 55,
             "verification": {"status": "unknown"}},
            {"value": "", "first_name": "Ghost", "last_name": "User",
             "position": "Engineer", "confidence": 0},
        ],
    }
}


@pytest.fixture()
def provider(monkeypatch):
    monkeypatch.setattr("app.config.HUNTER_API_KEY", "k")
    monkeypatch.setattr("app.config.HUNTER_MONTHLY_LOOKUPS", 50)
    return HunterProvider()


def _mock(monkeypatch, payload, *, status=200, capture=None):
    def fake_get(url, params=None, timeout=None):
        if capture is not None:
            capture.update(params or {})
        return httpx.Response(status, json=payload,
                              request=httpx.Request("GET", url))
    monkeypatch.setattr("app.sourcing.hunter.httpx.get", fake_get)


def test_unavailable_without_a_key(monkeypatch):
    monkeypatch.setattr("app.config.HUNTER_API_KEY", "")
    assert HunterProvider().available() is False


def test_search_parses_people_and_marks_email_quality(provider, monkeypatch, client):
    _mock(monkeypatch, DOMAIN_RESPONSE)
    with SessionLocal() as s:
        people = provider.search(company_name="Razorpay", domain="razorpay.com",
                                 titles=["engineering manager"], limit=3, session=s)
    assert [p.full_name for p in people] == ["Priya Sharma", "Arjun Rao"], \
        "the row with no email must be dropped"
    assert people[0].email_status == "verified"   # verification said valid
    assert people[1].email_status == "guessed"    # confidence 55, unverified
    assert people[0].persona == "eng_manager"


def test_company_email_pattern_is_kept_on_every_person(provider, monkeypatch, client):
    """The pattern lets a name from any other source become an address later
    without spending a credit — it is the most reusable thing in the payload."""
    _mock(monkeypatch, DOMAIN_RESPONSE)
    with SessionLocal() as s:
        people = provider.search(company_name="Razorpay", domain="razorpay.com",
                                 titles=[], limit=3, session=s)
    assert all(p.profile.get("company_pattern") == "{first}.{last}" for p in people)


def test_charges_for_results_returned_not_results_requested(provider, monkeypatch, client):
    _mock(monkeypatch, DOMAIN_RESPONSE)
    with SessionLocal() as s:
        provider.search(company_name="Razorpay", domain="razorpay.com",
                        titles=[], limit=10, session=s)
        s.commit()
        # Two usable emails came back out of a limit of 10.
        assert usage_this_month(s, "hunter") == 2


def test_never_asks_for_more_than_the_budget_allows(provider, monkeypatch, client):
    monkeypatch.setattr("app.config.HUNTER_MONTHLY_LOOKUPS", 3)
    sent = {}
    _mock(monkeypatch, DOMAIN_RESPONSE, capture=sent)
    with SessionLocal() as s:
        provider.search(company_name="Razorpay", domain="razorpay.com",
                        titles=[], limit=10, session=s)
    assert int(sent["limit"]) <= 3, "Hunter cannot refund; never over-ask"


def test_search_stops_entirely_once_the_budget_is_gone(provider, monkeypatch, client):
    monkeypatch.setattr("app.config.HUNTER_MONTHLY_LOOKUPS", 2)
    _mock(monkeypatch, DOMAIN_RESPONSE)
    with SessionLocal() as s:
        provider.search(company_name="Razorpay", domain="razorpay.com",
                        titles=[], limit=5, session=s)
        s.commit()
        monkeypatch.setattr("app.sourcing.hunter.httpx.get",
                            lambda *a, **k: pytest.fail("must not call when broke"))
        assert provider.search(company_name="Razorpay", domain="razorpay.com",
                               titles=[], limit=5, session=s) == []


def test_recruiter_titles_target_hr_engineers_target_it(provider, monkeypatch, client):
    sent = {}
    _mock(monkeypatch, DOMAIN_RESPONSE, capture=sent)
    with SessionLocal() as s:
        provider.search(company_name="X", domain="x.com",
                        titles=["technical recruiter"], limit=1, session=s)
        assert sent["department"] == "hr"
        provider.search(company_name="X", domain="x.com",
                        titles=["engineering manager"], limit=1, session=s)
        assert sent["department"] == "it"


def test_domain_is_preferred_over_company_name(provider, monkeypatch, client):
    """"Fi" and "Zeta" resolve to the wrong company by name, and a wrong
    domain means credits spent on strangers."""
    sent = {}
    _mock(monkeypatch, DOMAIN_RESPONSE, capture=sent)
    with SessionLocal() as s:
        provider.search(company_name="Fi", domain="fi.money", titles=[], limit=1, session=s)
    assert sent.get("domain") == "fi.money" and "company" not in sent


def test_only_personal_addresses_are_requested(provider, monkeypatch, client):
    sent = {}
    _mock(monkeypatch, DOMAIN_RESPONSE, capture=sent)
    with SessionLocal() as s:
        provider.search(company_name="X", domain="x.com", titles=[], limit=1, session=s)
    assert sent["type"] == "personal", "info@/careers@ are not humans"


@pytest.mark.parametrize("status", [401, 429, 500])
def test_api_failures_return_empty_and_do_not_raise(provider, monkeypatch, client, status):
    _mock(monkeypatch, {}, status=status)
    with SessionLocal() as s:
        assert provider.search(company_name="X", domain="x.com",
                               titles=[], limit=2, session=s) == []


def test_enrich_is_skipped_when_the_person_already_has_an_email(provider, monkeypatch, client):
    _mock(monkeypatch, DOMAIN_RESPONSE)
    with SessionLocal() as s:
        person = provider.search(company_name="Razorpay", domain="razorpay.com",
                                 titles=[], limit=2, session=s)[0]
        s.commit()
        before = usage_this_month(s, "hunter")
        monkeypatch.setattr("app.sourcing.hunter.httpx.get",
                            lambda *a, **k: pytest.fail("must not spend a credit"))
        provider.enrich(person, session=s)
        assert usage_this_month(s, "hunter") == before


def test_enrich_finds_a_missing_address(provider, monkeypatch, client):
    from app.sourcing.base import SourcedPerson
    _mock(monkeypatch, {"data": {"email": "neha@acme.com", "score": 92}})
    person = SourcedPerson(first_name="Neha", last_name="Gupta", company_name="Acme")
    with SessionLocal() as s:
        out = provider.enrich(person, session=s)
    assert out.email == "neha@acme.com"
    assert out.email_status == "verified"


def test_enrich_needs_enough_to_identify_the_person(provider, monkeypatch, client):
    from app.sourcing.base import SourcedPerson
    monkeypatch.setattr("app.sourcing.hunter.httpx.get",
                        lambda *a, **k: pytest.fail("must not call on a partial name"))
    with SessionLocal() as s:
        p = provider.enrich(SourcedPerson(first_name="Neha", company_name="Acme"), session=s)
    assert p.email == ""


def test_billed_providers_are_not_over_fetched_by_the_registry(provider, monkeypatch, client):
    """`search_people` over-fetches 4x to rank; doing that to Hunter would
    spend four credits per company to keep one."""
    from app.sourcing import registry
    sent = {}
    _mock(monkeypatch, DOMAIN_RESPONSE, capture=sent)
    monkeypatch.setattr(registry, "PROVIDERS", [provider])
    with SessionLocal() as s:
        registry.search_people(company_name="Razorpay", domain="razorpay.com",
                               limit=2, session=s)
    assert int(sent["limit"]) == 2, "billed provider must be asked for exactly `limit`"


# ------------------------------------- persona, from the live Hunter run

@pytest.mark.parametrize("title,expected", [
    # These two came back from a real sarvam.ai / hevodata.com search and
    # were both mislabelled "recruiter", which picks the wrong template.
    ("Head of Software", "eng_manager"),
    ("Vice President of Engineering", "eng_manager"),
    ("Director of Sales Engineering", "eng_manager"),
    ("Head of Security", "recruiter"),
    ("Technical Recruiter", "recruiter"),
    ("Talent Acquisition Partner", "ta"),
    ("Engineering Manager", "eng_manager"),
    ("Backend Engineer", "eng_manager"),
    ("Chief Technology Officer", "eng_manager"),
    ("Office Administrator", "recruiter"),
])
def test_persona_inference_covers_real_titles(title, expected):
    from app.sourcing.base import infer_persona
    assert infer_persona(title) == expected
