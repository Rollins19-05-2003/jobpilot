"""Sourcing layer: adapter parsing, persona inference, ranking, budget caps."""
import pytest

from app import config
from app.db import SessionLocal, consume, usage_this_month
from app.sourcing import registry
from app.sourcing.apollo import ApolloProvider, _to_person
from app.sourcing.base import SourcedPerson, infer_persona


class FakeResponse:
    def __init__(self, payload: dict, status: int = 200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict:
        return self._payload


# ------------------------------------------------------------- parsing

def test_apollo_person_parsing_normalises_fields():
    person = _to_person({
        "id": "p1", "first_name": "Priya", "last_name": "Sharma",
        "title": "Technical Recruiter", "linkedin_url": "https://linkedin.com/in/priya",
        "email": "priya@acme.com", "email_status": "verified",
        "organization": {"name": "Acme"}, "city": "Bangalore", "country": "India",
    })
    assert person.full_name == "Priya Sharma"
    assert person.provider == "apollo"
    assert person.has_email
    assert person.email_status == "verified"
    assert person.company_name == "Acme"
    assert person.location == "Bangalore, India"


def test_apollo_locked_email_placeholder_is_treated_as_missing():
    """Apollo returns a literal placeholder when the plan can't reveal an
    address. Storing that as an email would mean mailing a fake domain."""
    person = _to_person({
        "first_name": "A", "title": "Recruiter",
        "email": "email_not_unlocked@domain.com",
    })
    assert person.email == ""
    assert not person.has_email
    assert person.email_status == "unavailable"


@pytest.mark.parametrize("title,expected", [
    ("Technical Recruiter", "recruiter"),
    ("Head of Talent Acquisition", "ta"),
    ("Engineering Manager, Payments", "eng_manager"),
    ("Director of Engineering", "eng_manager"),
    ("Chief Happiness Officer", "recruiter"),   # safe default
])
def test_persona_inference(title, expected):
    assert infer_persona(title) == expected


def test_apollo_search_survives_a_dead_provider(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("apollo down")
    monkeypatch.setattr("app.config.APOLLO_API_KEY", "k")
    monkeypatch.setattr("app.sourcing.apollo.httpx.post", boom)
    with SessionLocal() as s:
        assert ApolloProvider().search(company_name="Acme", domain="acme.com",
                                       titles=["recruiter"], limit=3, session=s) == []


def test_apollo_search_filters_junk_rows(monkeypatch):
    monkeypatch.setattr("app.config.APOLLO_API_KEY", "k")
    payload = {"people": [
        {"id": "1", "first_name": "Priya", "title": "Recruiter"},
        {"id": "2", "first_name": "", "title": "Recruiter"},      # no name
        {"id": "3", "first_name": "Bob", "title": ""},            # no title
    ]}
    monkeypatch.setattr("app.sourcing.apollo.httpx.post",
                        lambda *a, **k: FakeResponse(payload))
    with SessionLocal() as s:
        found = ApolloProvider().search(company_name="Acme", domain="acme.com",
                                        titles=["recruiter"], limit=5, session=s)
    assert [p.first_name for p in found] == ["Priya"]


# ------------------------------------------------------------- ranking

def test_relevance_prefers_reachable_and_title_matched_people():
    manager_with_email = SourcedPerson(
        first_name="M", title="Engineering Manager, Backend Platform",
        email="m@acme.com")
    recruiter_no_email = SourcedPerson(first_name="R", title="Recruiter")
    assert (registry.relevance(manager_with_email, "Backend Engineer, Platform")
            > registry.relevance(recruiter_no_email, "Backend Engineer, Platform"))


def test_relevance_ignores_seniority_stopwords():
    """'Senior' matching 'Senior' should not be what ranks someone highly."""
    a = SourcedPerson(first_name="A", title="Senior Recruiter")
    b = SourcedPerson(first_name="B", title="Recruiter")
    assert registry.relevance(a, "Senior Backend Engineer") == \
           registry.relevance(b, "Senior Backend Engineer")


def test_search_returns_empty_when_no_provider_configured(monkeypatch):
    monkeypatch.setattr("app.config.APOLLO_API_KEY", "")
    monkeypatch.setattr("app.config.PDL_API_KEY", "")
    with SessionLocal() as s:
        assert registry.search_people(company_name="Acme", session=s) == []


# -------------------------------------------------------- budget ledger

def test_consume_enforces_monthly_budget(client):
    with SessionLocal() as s:
        assert consume(s, "apollo", 3, budget=5) is True
        assert consume(s, "apollo", 2, budget=5) is True
        # 6th unit would exceed the free tier — refuse before the provider does
        assert consume(s, "apollo", 1, budget=5) is False
        s.commit()
        assert usage_this_month(s, "apollo") == 5


def test_zero_budget_disables_a_provider(client):
    with SessionLocal() as s:
        assert consume(s, "pdl", 1, budget=0) is False


def test_enrich_does_not_spend_credits_when_email_already_known(monkeypatch, client):
    monkeypatch.setattr("app.config.APOLLO_API_KEY", "k")

    def explode(*a, **k):
        raise AssertionError("should not call Apollo for a known email")
    monkeypatch.setattr("app.sourcing.apollo.httpx.post", explode)

    person = SourcedPerson(first_name="P", email="p@acme.com")
    with SessionLocal() as s:
        ApolloProvider().enrich(person, session=s)
        assert usage_this_month(s, "apollo") == 0


def test_enrich_stops_when_budget_exhausted(monkeypatch, client):
    monkeypatch.setattr("app.config.APOLLO_API_KEY", "k")
    monkeypatch.setattr("app.config.APOLLO_MONTHLY_CREDITS", 1)

    calls = []
    monkeypatch.setattr("app.sourcing.apollo.httpx.post",
                        lambda *a, **k: calls.append(1) or FakeResponse({"person": {}}))

    with SessionLocal() as s:
        ApolloProvider().enrich(SourcedPerson(first_name="A", linkedin_url="u1"), session=s)
        ApolloProvider().enrich(SourcedPerson(first_name="B", linkedin_url="u2"), session=s)
        s.commit()
    assert len(calls) == 1, "second enrich must be refused locally, not sent"


def test_provider_status_reports_remaining_budget(client):
    r = client.get("/sourcing/providers")
    assert r.status_code == 200
    body = r.json()
    names = {p["provider"] for p in body["providers"]}
    assert {"apollo", "pdl"} <= names
    for p in body["providers"]:
        assert p["remaining"] <= p["monthly_budget"]
