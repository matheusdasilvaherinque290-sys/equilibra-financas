from __future__ import annotations

import json
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import security
import api as accounts_api
from api import router
from database import Base, get_db
from models import User
from notifications import local_today


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(security, "JWT_SECRET", "test-secret-key-for-equilibra-local-tests-32chars")
    accounts_api._attempts.clear()
    accounts_api._assistant_attempts.clear()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def test_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = test_db
    with TestClient(app) as test_client:
        yield test_client, factory
    engine.dispose()


def account(client, email="person@example.com"):
    response = client.post("/api/v1/auth/register", json={"email": email, "password": "correct-horse-battery-42", "consent": True})
    assert response.status_code == 201, response.text
    return response.json()


def test_login_accepts_valid_credentials_and_rejects_wrong_password(client):
    http, _ = client
    account(http, "login@example.com")
    http.cookies.clear()

    accepted = http.post("/api/v1/auth/login", json={
        "email": "LOGIN@example.com", "password": "correct-horse-battery-42",
    })
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["access_token"]
    assert http.cookies.get("equilibra_refresh")

    rejected = http.post("/api/v1/auth/login", json={
        "email": "login@example.com", "password": "a-different-password-123",
    })
    assert rejected.status_code == 401


def test_password_is_hashed_and_sync_is_user_scoped(client):
    http, factory = client
    first = account(http)
    token = first["access_token"]
    with factory() as db:
        user = db.scalar(select(User).where(User.email == "person@example.com"))
        assert user.password_hash != "correct-horse-battery-42"

    payload = {"base_revision": 0, "data": {
        "transactions": [{"id": "tx-a", "description": "Conta", "amount": 52.4, "type": "expense", "date": "2026-12-01", "status": "realized", "category": "Moradia"}],
        "goals": [{"id": "goal-a", "name": "Reserva", "target": 1000, "saved": 100, "milestones": [{"id": "step-a", "title": "Começar", "done": True}], "history": [{"date": "2026-12-01", "saved": 100}]}],
        "investments": [], "debts": [], "skippedOccurrences": []}}
    response = http.put("/api/v1/sync", headers={"Authorization": f"Bearer {token}"}, json=payload)
    assert response.status_code == 200, response.text


def test_generative_assistant_requires_explicit_consent(client, monkeypatch):
    http, _ = client
    tokens = account(http, "ai-consent@example.com")
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    calls = []
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(accounts_api, "_openai_financial_answer", lambda question, overview, proactive=False: calls.append(question) or ("Dica de teste.", "test-model"))

    local = http.post("/api/v1/assistant/query", headers=headers, json={"question": "Como posso organizar?"})
    assert local.status_code == 200, local.text
    assert local.json()["model_connected"] is False
    assert calls == []

    generated = http.post("/api/v1/assistant/query", headers=headers, json={"question": "Como posso organizar?", "ai_consent": True})
    assert generated.status_code == 200, generated.text
    assert generated.json()["model_connected"] is True
    assert generated.json()["answer"] == "Dica de teste."
    assert calls == ["Como posso organizar?"]


def test_generative_assistant_stays_local_when_provider_is_paused(client, monkeypatch):
    http, _ = client
    tokens = account(http, "ai-paused@example.com")
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    monkeypatch.setenv("OPENAI_API_KEY", "configured-but-out-of-credits")
    monkeypatch.setenv("OPENAI_GENERATIVE_ENABLED", "false")
    monkeypatch.setattr(accounts_api, "_openai_financial_answer", lambda *args, **kwargs: pytest.fail("Paused provider must not be called"))

    status = http.get("/api/v1/assistant/status").json()
    assert status["generative_available"] is False
    assert status["generative_configured"] is True
    assert status["generative_reason"] == "credits_unavailable"

    response = http.post("/api/v1/assistant/query", headers=headers, json={
        "question": "Como posso organizar meus gastos?", "ai_consent": True,
    })
    assert response.status_code == 200
    assert response.json()["model_connected"] is False
    assert response.json()["ai_available"] is False
    assert "créditos disponíveis" in response.json()["warning"]


def test_ai_provider_receives_aggregates_without_transaction_identity(monkeypatch):
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"output":[{"type":"message","content":[{"type":"output_text","text":"Revise suas despesas registradas."}]}]}'

    def fake_urlopen(request, timeout):
        captured["body"] = json.loads(request.data)
        captured["authorization"] = request.get_header("Authorization")
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-6-luna")
    monkeypatch.setattr(accounts_api, "urlopen", fake_urlopen)
    overview = {
        "period": {"through": "2026-12-02"},
        "record_coverage": {"realized_count": 7, "planned_count": 2, "income_count": 2, "expense_count": 4, "savings_count": 1},
        "actual": {"income": 3000, "expenses": 1200, "savings": 100, "balance_after_savings": 1700},
        "planned_this_month": {"income": 0, "expenses": 200},
        "expense_by_category": {"Moradia": 800, "Alimentação": 400},
        "goals": [{"name": "Meta com nome privado", "target": 5000, "saved": 800}],
        "debts": [{"name": "Credor com nome privado", "balance": 900, "monthly_interest_pct": 2, "minimum_payment": 100}],
        "debt_balance_total": 900,
        "next_expected_income": {"description": "Empregador com nome privado"},
        "transaction_description": "Compra com nome privado",
    }

    answer, model = accounts_api._openai_financial_answer("Me dê uma dica", overview, proactive=True)
    prompt = captured["body"]["input"]
    assert captured["body"]["store"] is False
    assert captured["authorization"] == "Bearer test-key"
    assert captured["timeout"] <= 30
    assert "nome privado" not in prompt
    assert "Compra" not in prompt
    assert '"expenses": 1200' in prompt
    assert '"realized_count": 7' in prompt
    assert answer == "Revise suas despesas registradas."
    assert model == "gpt-6-luna"
    saved = http.get("/api/v1/sync", headers={"Authorization": f"Bearer {token}"}).json()
    assert saved["revision"] == 1
    assert saved["data"]["transactions"][0]["amount"] == 52.4
    assert saved["data"]["goals"][0]["milestones"][0]["done"] is True

    second = account(http, "other@example.com")
    other = http.get("/api/v1/sync", headers={"Authorization": f"Bearer {second['access_token']}"}).json()
    assert other["data"]["transactions"] == []
    assert other["data"]["goals"] == []


def test_stale_revision_is_rejected_without_overwriting_data(client):
    http, _ = client
    token = account(http)["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    first = {"base_revision": 0, "data": {"transactions": [], "goals": [], "investments": [], "debts": [], "skippedOccurrences": []}}
    assert http.put("/api/v1/sync", headers=headers, json=first).status_code == 200
    stale = {**first, "data": {**first["data"], "transactions": [{"id": "stale", "description": "T", "amount": 1, "type": "expense", "date": "2026-12-01"}]}}
    assert http.put("/api/v1/sync", headers=headers, json=stale).status_code == 409
    current = http.get("/api/v1/sync", headers=headers).json()
    assert current["data"]["transactions"] == []


def test_refresh_rotation_and_logout_revocation(client):
    http, _ = client
    registered = http.post("/api/v1/auth/register", json={"email": "refresh@example.com", "password": "correct-horse-battery-42", "consent": True})
    first_cookie = http.cookies.get("equilibra_refresh")
    refreshed = http.post("/api/v1/auth/refresh")
    assert refreshed.status_code == 200
    second_cookie = http.cookies.get("equilibra_refresh")
    assert first_cookie != second_cookie
    assert http.post("/api/v1/auth/refresh", headers={"Origin": "https://attacker.example"}).status_code == 403
    token = refreshed.json()["access_token"]
    assert http.post("/api/v1/auth/logout", headers={"Authorization": f"Bearer {token}"}).status_code == 204
    assert http.get("/api/v1/sync", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_registration_requires_storage_consent_and_account_can_be_erased(client):
    http, _ = client
    refused = http.post("/api/v1/auth/register", json={"email": "refused@example.com", "password": "correct-horse-battery-42"})
    assert refused.status_code == 400
    created = account(http, "erase@example.com")
    response = http.delete("/api/v1/auth/account", headers={"Authorization": f"Bearer {created['access_token']}"}, json={"password": "incorrect"})
    assert response.status_code == 403
    erased = http.delete("/api/v1/auth/account", headers={"Authorization": f"Bearer {created['access_token']}"}, json={"password": "correct-horse-battery-42"})
    assert erased.status_code == 204
    assert http.get("/api/v1/sync", headers={"Authorization": f"Bearer {created['access_token']}"}).status_code == 401


def test_due_alert_is_contextual_and_assistant_does_not_claim_spendable_cash(client):
    http, _ = client
    token = account(http)["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    due_date = (local_today() + timedelta(days=2)).isoformat()
    data = {"transactions": [{"id": "bill", "description": "Internet", "amount": 89, "type": "expense", "date": due_date, "status": "planned", "category": "Moradia"}], "goals": [], "investments": [], "debts": [], "skippedOccurrences": []}
    written = http.put("/api/v1/sync", headers=headers, json={"base_revision": 0, "data": data})
    assert written.status_code == 200, written.text
    alerts = http.get("/api/v1/notifications", headers=headers).json()["items"]
    assert any("vencimento" in item["title"] for item in alerts)
    answer = http.post("/api/v1/assistant/query", headers=headers, json={"question": "Quanto posso gastar até o próximo pagamento?"}).json()
    assert "não tem o saldo atual confirmado" in answer["answer"]
    assert answer["model_connected"] is False
    assert answer["read_only"] is True


def test_analysis_includes_only_aggregate_record_counts_for_current_month(client):
    http, _ = client
    token = account(http)["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    today = local_today().isoformat()
    data = {
        "transactions": [
            {"id": "pay", "description": "Salary private", "amount": 3000, "type": "income", "date": today},
            {"id": "bill", "description": "Private purchase", "amount": 450, "type": "expense", "date": today},
            {"id": "save", "description": "Private saving", "amount": 200, "type": "saving", "date": today},
            {"id": "future", "description": "Planned bill", "amount": 80, "type": "expense", "date": today, "status": "planned"},
        ],
        "goals": [], "investments": [], "debts": [], "skippedOccurrences": [],
    }
    written = http.put("/api/v1/sync", headers=headers, json={"base_revision": 0, "data": data})
    assert written.status_code == 200, written.text
    overview = http.get("/api/v1/analysis/overview", headers=headers).json()
    assert overview["record_coverage"] == {
        "realized_count": 3, "planned_count": 1,
        "income_count": 1, "expense_count": 1, "savings_count": 1,
    }

