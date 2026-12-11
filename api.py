"""Versioned authenticated API for account sessions and cross-device state sync."""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import Request as URLRequest, urlopen
from collections import defaultdict, deque
from datetime import date, datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database import get_db
from models import AuthSession, DebtRecord, FinancialAlert, GoalRecord, InvestmentRecord, SyncState, TransactionRecord, User, utcnow
from notifications import evaluate_user_alerts, local_today
from security import ACCESS_MINUTES, REFRESH_DAYS, access_token, decode_access, hash_password, hash_token, new_refresh_token, new_session_id, refresh_expiry, verify_password

router = APIRouter(prefix="/api/v1", tags=["account-and-sync"])
bearer = HTTPBearer(auto_error=False)
COOKIE_NAME = "equilibra_refresh"
COOKIE_PATH = "/api/v1/auth"
MAX_SNAPSHOT_BYTES = 2_000_000
MAX_TRANSACTIONS = 10_000
MAX_GOALS = 500
MAX_INVESTMENTS = 500
_attempts: dict[str, deque[float]] = defaultdict(deque)
_assistant_attempts: dict[str, deque[float]] = defaultdict(deque)


def _refresh_alerts_safely(db: Session, user_id: str) -> None:
    """Alert generation must not turn a successful sync or read into a failure."""
    try:
        evaluate_user_alerts(db, user_id)
    except Exception:
        db.rollback()
        logging.warning("A análise de alertas falhou para uma conta.")


class Credentials(BaseModel):
    email: EmailStr
    password: str = Field(min_length=12, max_length=128)
    consent: bool = False


class SnapshotWrite(BaseModel):
    base_revision: int = Field(ge=0)
    data: dict[str, Any]
    model_config = ConfigDict(extra="forbid")

    @field_validator("data")
    @classmethod
    def validate_data(cls, data: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")) > MAX_SNAPSHOT_BYTES:
            raise ValueError("Dados financeiros acima do limite de 2 MB.")
        expected = {"transactions": list, "goals": list, "investments": list, "debts": list}
        for key, kind in expected.items():
            if not isinstance(data.get(key, []), kind):
                raise ValueError(f"Campo {key} inválido.")
        limits = {"transactions": MAX_TRANSACTIONS, "goals": MAX_GOALS, "investments": MAX_INVESTMENTS, "debts": MAX_GOALS}
        for key, limit in limits.items():
            if len(data.get(key, [])) > limit:
                raise ValueError(f"Limite excedido para {key}.")
            ids = [str(row.get("id", "")) for row in data.get(key, []) if isinstance(row, dict)]
            if len(ids) != len(set(ids)):
                raise ValueError(f"Há identificadores repetidos em {key}.")
        for row in data.get("transactions", []):
            if not isinstance(row, dict) or not row.get("id") or len(str(row.get("id"))) > 100 or not str(row.get("description", "")).strip() or len(str(row.get("description", ""))) > 120:
                raise ValueError("Movimentação inválida.")
            try:
                amount = float(row["amount"])
            except (KeyError, TypeError, ValueError):
                raise ValueError("Valor de movimentação inválido.") from None
            if not 0 < amount <= 1_000_000_000_000 or row.get("type") not in {"income", "expense", "saving"}:
                raise ValueError("Valor ou tipo de movimentação inválido.")
            if row.get("status", "realized") not in {"realized", "planned"} or row.get("expenseKind", "variable") not in {"fixed", "variable"}:
                raise ValueError("Situação ou classificação de movimentação inválida.")
            if row.get("recurrence", "Única") not in {"Única", "Semanal", "Quinzenal", "Mensal", "Trimestral", "Semestral", "Anual"}:
                raise ValueError("Frequência de movimentação inválida.")
            date = str(row.get("date", ""))
            try:
                datetime.strptime(date, "%Y-%m-%d")
            except ValueError:
                raise ValueError("Data de movimentação inválida.") from None
            if row.get("realizedDate"):
                try:
                    datetime.strptime(str(row["realizedDate"]), "%Y-%m-%d")
                except ValueError:
                    raise ValueError("Data efetiva inválida.") from None
            bounds = (row.get("amountMin"), row.get("amountMax"))
            if (bounds[0] is None) != (bounds[1] is None):
                raise ValueError("A estimativa precisa de valor mínimo e máximo.")
            if bounds[0] is not None:
                try:
                    low, high = float(bounds[0]), float(bounds[1])
                except (TypeError, ValueError):
                    raise ValueError("Faixa estimada inválida.") from None
                if low <= 0 or high < low or high > 1_000_000_000_000:
                    raise ValueError("Faixa estimada fora dos limites.")
        for row in data.get("goals", []):
            if not isinstance(row, dict) or not row.get("id") or len(str(row.get("id"))) > 100 or not str(row.get("name", "")).strip() or len(str(row.get("name"))) > 100:
                raise ValueError("Meta inválida.")
            try:
                target, saved = float(row["target"]), float(row.get("saved", 0))
            except (KeyError, TypeError, ValueError):
                raise ValueError("Valores da meta inválidos.") from None
            if target <= 0 or saved < 0 or target > 1_000_000_000_000:
                raise ValueError("Valores da meta fora dos limites.")
            if row.get("dueISO"):
                try:
                    datetime.strptime(str(row["dueISO"]), "%Y-%m")
                except ValueError:
                    raise ValueError("Prazo da meta inválido.") from None
            if not isinstance(row.get("milestones", []), list) or len(row.get("milestones", [])) > 30 or not isinstance(row.get("history", []), list) or len(row.get("history", [])) > 5000:
                raise ValueError("Etapas ou histórico da meta inválido.")
        for row in data.get("investments", []):
            if not isinstance(row, dict) or not row.get("id") or len(str(row.get("id"))) > 100 or not str(row.get("name", "")).strip() or len(str(row.get("name"))) > 100:
                raise ValueError("Investimento inválido.")
            try:
                amount = float(row.get("amount", 0))
                quantity = float(row.get("quantity", 0))
            except (TypeError, ValueError):
                raise ValueError("Valores de investimento inválidos.") from None
            symbol = str(row.get("symbol", ""))
            if amount < 0 or amount > 1_000_000_000_000 or quantity < 0 or quantity > 1_000_000_000 or len(symbol) > 20 or not (amount > 0 or (symbol and quantity > 0)):
                raise ValueError("Informe o valor manual ou o ticker e a quantidade do investimento.")
        for row in data.get("debts", []):
            if not isinstance(row, dict) or not row.get("id") or len(str(row.get("id"))) > 100 or not str(row.get("name", "")).strip() or len(str(row.get("name"))) > 100:
                raise ValueError("Dívida inválida.")
            try:
                balance, interest = float(row["balance"]), float(row.get("monthlyInterestPct", 0))
                payment = float(row.get("minimumPayment", 0))
            except (KeyError, TypeError, ValueError):
                raise ValueError("Valores da dívida inválidos.") from None
            if balance < 0 or interest < 0 or interest > 100 or payment < 0 or balance > 1_000_000_000_000:
                raise ValueError("Valores da dívida fora dos limites.")
            due_day = row.get("dueDay")
            if due_day is not None and (not isinstance(due_day, int) or isinstance(due_day, bool) or not 1 <= due_day <= 31):
                raise ValueError("Dia de vencimento inválido.")
        skipped = data.get("skippedOccurrences", [])
        if not isinstance(skipped, list) or len(skipped) > 20_000 or any(not isinstance(v, str) or len(v) > 160 for v in skipped):
            raise ValueError("Lista de ocorrências ignoradas inválida.")
        return data


class AssistantQuestion(BaseModel):
    question: str = Field(min_length=2, max_length=800)
    ai_consent: bool = False
    proactive: bool = False


class DeleteAccountRequest(BaseModel):
    password: str = Field(min_length=1, max_length=128)


def _limited(request: Request, label: str, limit: int = 12, window: int = 300) -> None:
    now = time.monotonic()
    if len(_attempts) > 10_000:
        for stale_key in list(_attempts):
            if not _attempts[stale_key] or _attempts[stale_key][-1] < now - window:
                _attempts.pop(stale_key, None)
    key = f"{request.client.host if request.client else 'unknown'}:{label}"
    hits = _attempts[key]
    while hits and hits[0] < now - window:
        hits.popleft()
    if len(hits) >= limit:
        raise HTTPException(status_code=429, detail="Muitas tentativas. Aguarde alguns minutos e tente novamente.")
    hits.append(now)


def _limited_assistant(user_id: str, limit: int = 10, window: int = 300) -> None:
    now = time.monotonic()
    hits = _assistant_attempts[user_id]
    while hits and hits[0] < now - window:
        hits.popleft()
    if len(hits) >= limit:
        raise HTTPException(status_code=429, detail="O consultor está sendo usado muitas vezes. Aguarde alguns minutos e tente novamente.")
    hits.append(now)


def _same_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin:
        from urllib.parse import urlparse
        parsed = urlparse(origin)
        if parsed.netloc != request.url.netloc or parsed.scheme != request.url.scheme:
            raise HTTPException(status_code=403, detail="Origem da solicitação não permitida.")


def _set_refresh_cookie(response: Response, token: str) -> None:
    response.set_cookie(COOKIE_NAME, token, max_age=REFRESH_DAYS * 86400, httponly=True,
                        secure=os.getenv("APP_ENV", "development") == "production",
                        samesite="strict", path=COOKIE_PATH)


def _clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(COOKIE_NAME, path=COOKIE_PATH, httponly=True,
                           secure=os.getenv("APP_ENV", "development") == "production", samesite="strict")


def _expired(value: datetime) -> bool:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value <= datetime.now(timezone.utc)


def _issue_session(user: User, request: Request, db: Session, response: Response) -> dict[str, Any]:
    active = db.scalars(select(AuthSession).where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None), AuthSession.expires_at > utcnow()).order_by(AuthSession.created_at.asc())).all()
    while len(active) >= 8:
        active[0].revoked_at = utcnow()
        active.pop(0)
    session_id = new_session_id()
    refresh = new_refresh_token()
    session = AuthSession(id=session_id, user_id=user.id, refresh_hash=hash_token(refresh), expires_at=refresh_expiry(), user_agent=request.headers.get("user-agent", "")[:300])
    db.add(session)
    db.commit()
    _set_refresh_cookie(response, refresh)
    return {"access_token": access_token(user.id, session_id), "token_type": "bearer", "expires_in": ACCESS_MINUTES * 60, "user": {"id": user.id, "email": user.email}}


def current_user(credentials: HTTPAuthorizationCredentials | None = Depends(bearer), db: Session = Depends(get_db)) -> User:
    if not credentials:
        raise HTTPException(status_code=401, detail="Entre na sua conta para continuar.", headers={"WWW-Authenticate": "Bearer"})
    try:
        claims = decode_access(credentials.credentials)
    except Exception:
        raise HTTPException(status_code=401, detail="Sessão expirada ou inválida.", headers={"WWW-Authenticate": "Bearer"}) from None
    session = db.get(AuthSession, claims["sid"])
    user = db.get(User, claims["sub"])
    if not session or not user or user.disabled_at or session.user_id != user.id or session.revoked_at or _expired(session.expires_at):
        raise HTTPException(status_code=401, detail="Sessão encerrada ou expirada.", headers={"WWW-Authenticate": "Bearer"})
    return user


@router.post("/auth/register", status_code=status.HTTP_201_CREATED)
def register(body: Credentials, request: Request, response: Response, db: Session = Depends(get_db)) -> dict[str, Any]:
    signup_default = "false" if os.getenv("APP_ENV", "development") == "production" else "true"
    if os.getenv("ALLOW_SIGNUP", signup_default).lower() != "true":
        raise HTTPException(status_code=403, detail="Cadastro temporariamente fechado.")
    if not body.consent:
        raise HTTPException(status_code=400, detail="Confirme que entende e autoriza o armazenamento sincronizado dos seus dados financeiros.")
    _limited(request, "register", limit=5)
    email = str(body.email).strip().lower()
    if db.scalar(select(User.id).where(User.email == email)):
        raise HTTPException(status_code=409, detail="Não foi possível criar a conta com esse e-mail.")
    user = User(id=str(uuid.uuid4()), email=email, password_hash=hash_password(body.password), consent_at=utcnow())
    db.add(user)
    try:
        db.flush()
        db.add(SyncState(user_id=user.id, revision=0))
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Não foi possível criar a conta com esse e-mail.") from None
    return _issue_session(user, request, db, response)


@router.post("/auth/login")
def login(body: Credentials, request: Request, response: Response, db: Session = Depends(get_db)) -> dict[str, Any]:
    _limited(request, "login", limit=10)
    user = db.scalar(select(User).where(User.email == str(body.email).strip().lower()))
    if not user or user.disabled_at or not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="E-mail ou senha inválidos.")
    return _issue_session(user, request, db, response)


@router.post("/auth/refresh")
def refresh(request: Request, response: Response, db: Session = Depends(get_db)) -> dict[str, Any]:
    _same_origin(request)
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        raise HTTPException(status_code=401, detail="Sessão expirada. Entre novamente.")
    session = db.scalar(select(AuthSession).where(AuthSession.refresh_hash == hash_token(token)))
    if not session or session.revoked_at or _expired(session.expires_at):
        _clear_refresh_cookie(response)
        raise HTTPException(status_code=401, detail="Sessão expirada. Entre novamente.")
    user = db.get(User, session.user_id)
    if not user or user.disabled_at:
        session.revoked_at = utcnow()
        db.commit()
        _clear_refresh_cookie(response)
        raise HTTPException(status_code=401, detail="Conta indisponível.")
    rotated = new_refresh_token()
    result = db.execute(update(AuthSession).where(AuthSession.id == session.id,
        AuthSession.refresh_hash == hash_token(token), AuthSession.revoked_at.is_(None),
        AuthSession.expires_at > utcnow()).values(refresh_hash=hash_token(rotated), expires_at=refresh_expiry()))
    if result.rowcount != 1:
        db.rollback()
        _clear_refresh_cookie(response)
        raise HTTPException(status_code=401, detail="Sessão já utilizada ou expirada. Entre novamente.")
    db.commit()
    _set_refresh_cookie(response, rotated)
    return {"access_token": access_token(user.id, session.id), "token_type": "bearer", "expires_in": ACCESS_MINUTES * 60, "user": {"id": user.id, "email": user.email}}


@router.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(request: Request, response: Response, credentials: HTTPAuthorizationCredentials | None = Depends(bearer), db: Session = Depends(get_db)) -> Response:
    _same_origin(request)
    token = request.cookies.get(COOKIE_NAME)
    if token:
        session = db.scalar(select(AuthSession).where(AuthSession.refresh_hash == hash_token(token)))
        if session and not session.revoked_at:
            session.revoked_at = utcnow()
            db.commit()
    elif credentials:
        try:
            claims = decode_access(credentials.credentials)
            session = db.get(AuthSession, claims["sid"])
            if session and not session.revoked_at:
                session.revoked_at = utcnow()
                db.commit()
        except Exception:
            pass
    _clear_refresh_cookie(response)
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.get("/auth/me")
def me(user: User = Depends(current_user), credentials: HTTPAuthorizationCredentials | None = Depends(bearer), db: Session = Depends(get_db)) -> dict[str, Any]:
    current_id = None
    if credentials:
        try:
            current_id = decode_access(credentials.credentials)["sid"]
        except Exception:
            pass
    sessions = db.scalars(select(AuthSession).where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None), AuthSession.expires_at > utcnow()).order_by(AuthSession.created_at.desc())).all()
    return {"id": user.id, "email": user.email, "sessions": [{"id": s.id, "created_at": s.created_at.isoformat(), "current_device": s.id == current_id, "device": (s.user_agent or "Dispositivo")[:100]} for s in sessions]}


@router.get("/sync")
def read_sync(user: User = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    state = db.get(SyncState, user.id)
    if not state:
        state = SyncState(user_id=user.id, revision=0)
        db.add(state)
        db.commit()
    transactions = db.scalars(select(TransactionRecord).where(TransactionRecord.user_id == user.id).order_by(TransactionRecord.date.desc(), TransactionRecord.id)).all()
    goals = db.scalars(select(GoalRecord).where(GoalRecord.user_id == user.id).order_by(GoalRecord.name)).all()
    investments = db.scalars(select(InvestmentRecord).where(InvestmentRecord.user_id == user.id).order_by(InvestmentRecord.name)).all()
    debts = db.scalars(select(DebtRecord).where(DebtRecord.user_id == user.id).order_by(DebtRecord.name)).all()
    transaction_data = []
    for x in transactions:
        row = json.loads(x.extra_json)
        row.update({"id": x.id, "description": x.description, "amount": float(x.amount), "type": x.type,
                    "category": x.category, "date": x.date.isoformat(), "recurrence": x.recurrence,
                    "realizedDate": x.realized_date.isoformat() if x.realized_date else None,
                    "plannedAmount": float(x.planned_amount) if x.planned_amount is not None else None,
                    "amountMin": float(x.amount_min) if x.amount_min is not None else None,
                    "amountMax": float(x.amount_max) if x.amount_max is not None else None,
                    "status": x.status, "expenseKind": x.expense_kind, "seriesId": x.series_id, "generated": x.generated})
        transaction_data.append(row)
    goal_data = []
    for x in goals:
        row = json.loads(x.extra_json)
        row.update({"id": x.id, "name": x.name, "target": float(x.target), "saved": float(x.saved),
                    "description": x.description, "dueISO": x.due_iso,
                    "milestones": json.loads(x.milestones_json), "history": json.loads(x.history_json)})
        goal_data.append(row)
    investment_data = []
    for x in investments:
        row = json.loads(x.extra_json)
        row.update({"id": x.id, "name": x.name, "kind": x.kind, "amount": float(x.amount),
                    "symbol": x.symbol, "quantity": float(x.quantity)})
        investment_data.append(row)
    debt_data = []
    for x in debts:
        row = json.loads(x.extra_json)
        row.update({"id": x.id, "name": x.name, "balance": float(x.balance),
                    "monthlyInterestPct": float(x.monthly_interest_pct), "minimumPayment": float(x.minimum_payment), "dueDay": x.due_day})
        debt_data.append(row)
    return {"revision": state.revision, "updated_at": state.updated_at.isoformat() if state.updated_at else None,
            "data": {"transactions": transaction_data, "goals": goal_data, "investments": investment_data, "debts": debt_data,
                     "skippedOccurrences": json.loads(state.skipped_occurrences_json)}}


@router.put("/sync")
def write_sync(body: SnapshotWrite, user: User = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    data = body.data
    transaction_rows, goal_rows, investment_rows, debt_rows = [], [], [], []
    def extra_fields(row: dict[str, Any], canonical: set[str]) -> str:
        extra = {key: value for key, value in row.items() if key not in canonical}
        return json.dumps(extra, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

    for row in data.get("transactions", []):
        transaction_rows.append(TransactionRecord(id=str(row["id"]), user_id=user.id, description=str(row["description"]),
            amount=float(row["amount"]), planned_amount=float(row["plannedAmount"]) if row.get("plannedAmount") is not None else None,
            amount_min=float(row["amountMin"]) if row.get("amountMin") is not None else None,
            amount_max=float(row["amountMax"]) if row.get("amountMax") is not None else None,
            type=row["type"], category=str(row.get("category", "Outros"))[:60],
            date=date.fromisoformat(row["date"]), realized_date=date.fromisoformat(row["realizedDate"]) if row.get("realizedDate") else None,
            recurrence=str(row.get("recurrence", "Única"))[:24],
            status=str(row.get("status", "realized"))[:16], expense_kind=str(row.get("expenseKind", "variable"))[:16],
            series_id=str(row["seriesId"]) if row.get("seriesId") else None, generated=bool(row.get("generated", False)),
            extra_json=extra_fields(row, {"id", "description", "amount", "plannedAmount", "amountMin", "amountMax", "type", "category", "date", "realizedDate", "recurrence", "status", "expenseKind", "seriesId", "generated"})))
    for row in data.get("goals", []):
        goal_rows.append(GoalRecord(id=str(row["id"]), user_id=user.id, name=str(row["name"])[:100], target=float(row["target"]),
            saved=float(row.get("saved", 0)), description=str(row.get("description", "")),
            due_iso=str(row["dueISO"])[:10] if row.get("dueISO") else None,
            milestones_json=json.dumps(row.get("milestones", []), ensure_ascii=False, allow_nan=False),
            history_json=json.dumps(row.get("history", []), ensure_ascii=False, allow_nan=False),
            extra_json=extra_fields(row, {"id", "name", "target", "saved", "description", "dueISO", "milestones", "history"})))
    for row in data.get("investments", []):
        investment_rows.append(InvestmentRecord(id=str(row["id"]), user_id=user.id, name=str(row["name"])[:100],
            kind=str(row.get("kind", "Outro"))[:60], amount=float(row.get("amount", 0)), symbol=str(row.get("symbol", ""))[:20],
            quantity=float(row.get("quantity", 0)),
            extra_json=extra_fields(row, {"id", "name", "kind", "amount", "symbol", "quantity"})))
    for row in data.get("debts", []):
        debt_rows.append(DebtRecord(id=str(row["id"]), user_id=user.id, name=str(row["name"])[:100], balance=float(row["balance"]),
            monthly_interest_pct=float(row.get("monthlyInterestPct", 0)), minimum_payment=float(row.get("minimumPayment", 0)),
            due_day=int(row["dueDay"]) if row.get("dueDay") else None,
            extra_json=extra_fields(row, {"id", "name", "balance", "monthlyInterestPct", "minimumPayment", "dueDay"})))
    skipped_json = json.dumps(data.get("skippedOccurrences", []), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    result = db.execute(update(SyncState).where(SyncState.user_id == user.id, SyncState.revision == body.base_revision).values(revision=body.base_revision + 1, skipped_occurrences_json=skipped_json, updated_at=utcnow()))
    if result.rowcount != 1:
        db.rollback()
        raise HTTPException(status_code=409, detail="Os dados foram alterados em outro dispositivo. Atualize antes de salvar.")
    for model in (TransactionRecord, GoalRecord, InvestmentRecord, DebtRecord):
        db.execute(delete(model).where(model.user_id == user.id))
    db.add_all(transaction_rows + goal_rows + investment_rows + debt_rows)
    db.commit()
    _refresh_alerts_safely(db, user.id)
    return {"revision": body.base_revision + 1, "updated_at": utcnow().isoformat()}


def _overview(user: User, db: Session) -> dict[str, Any]:
    today = local_today()
    month_start = today.replace(day=1)
    next_month = (month_start + timedelta(days=32)).replace(day=1)
    rows = db.scalars(select(TransactionRecord).where(TransactionRecord.user_id == user.id)).all()
    actual = [x for x in rows if x.status == "realized" and month_start <= (x.realized_date or x.date) < next_month]
    planned = [x for x in rows if x.status == "planned" and month_start <= x.date < next_month]
    income = sum(float(x.amount) for x in actual if x.type == "income")
    expenses = sum(float(x.amount) for x in actual if x.type == "expense")
    savings = sum(float(x.amount) for x in actual if x.type == "saving")
    planned_income = sum(float(x.amount) for x in planned if x.type == "income")
    planned_expenses = sum(float(x.amount) for x in planned if x.type == "expense")
    planned_income_min = sum(float(x.amount_min if x.amount_min is not None else x.amount) for x in planned if x.type == "income")
    planned_income_max = sum(float(x.amount_max if x.amount_max is not None else x.amount) for x in planned if x.type == "income")
    planned_expenses_min = sum(float(x.amount_min if x.amount_min is not None else x.amount) for x in planned if x.type == "expense")
    planned_expenses_max = sum(float(x.amount_max if x.amount_max is not None else x.amount) for x in planned if x.type == "expense")
    by_category: dict[str, float] = {}
    for x in actual:
        if x.type == "expense":
            by_category[x.category] = by_category.get(x.category, 0) + float(x.amount)
    upcoming_income = db.scalars(select(TransactionRecord).where(TransactionRecord.user_id == user.id,
        TransactionRecord.type == "income", TransactionRecord.status == "planned", TransactionRecord.date >= today).order_by(TransactionRecord.date).limit(1)).first()
    debts = db.scalars(select(DebtRecord).where(DebtRecord.user_id == user.id)).all()
    goals = db.scalars(select(GoalRecord).where(GoalRecord.user_id == user.id)).all()
    _refresh_alerts_safely(db, user.id)
    alert_rows = db.scalars(select(FinancialAlert).where(FinancialAlert.user_id == user.id, FinancialAlert.read_at.is_(None)).order_by(FinancialAlert.created_at.desc()).limit(50)).all()
    return {"period": {"from": month_start.isoformat(), "through": today.isoformat()},
        "actual": {"income": round(income, 2), "expenses": round(expenses, 2), "savings": round(savings, 2), "balance_after_savings": round(income-expenses-savings, 2)},
        "record_coverage": {"realized_count": len(actual), "planned_count": len(planned),
            "income_count": sum(1 for x in actual if x.type == "income"),
            "expense_count": sum(1 for x in actual if x.type == "expense"),
            "savings_count": sum(1 for x in actual if x.type == "saving")},
        "planned_this_month": {"income": round(planned_income, 2), "income_min": round(planned_income_min, 2),
            "income_max": round(planned_income_max, 2), "expenses": round(planned_expenses, 2),
            "expenses_min": round(planned_expenses_min, 2), "expenses_max": round(planned_expenses_max, 2)},
        "expense_by_category": dict(sorted(by_category.items(), key=lambda row: row[1], reverse=True)),
        "next_expected_income": {"date": upcoming_income.date.isoformat(), "amount": float(upcoming_income.amount),
            "amount_min": float(upcoming_income.amount_min if upcoming_income.amount_min is not None else upcoming_income.amount),
            "amount_max": float(upcoming_income.amount_max if upcoming_income.amount_max is not None else upcoming_income.amount),
            "description": upcoming_income.description} if upcoming_income else None,
        "debts": [{"name": d.name, "balance": float(d.balance), "monthly_interest_pct": float(d.monthly_interest_pct), "minimum_payment": float(d.minimum_payment)} for d in debts],
        "debt_balance_total": round(sum(float(d.balance) for d in debts), 2),
        "goals": [{"name": g.name, "target": float(g.target), "saved": float(g.saved), "due": g.due_iso} for g in goals],
        "alerts": [{"id": a.id, "title": a.title, "detail": a.detail, "severity": a.severity, "created_at": a.created_at.isoformat()} for a in alert_rows],
        "spendable_balance": None,
        "limits": ["Saldo disponível para gastar não é calculado: falta um saldo inicial confirmado e a visão de todas as contas.", "Valores previstos não são considerados realizados."]}


@router.get("/analysis/overview")
def analysis_overview(user: User = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    return _overview(user, db)


@router.get("/notifications")
def list_notifications(user: User = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    _refresh_alerts_safely(db, user.id)
    rows = db.scalars(select(FinancialAlert).where(FinancialAlert.user_id == user.id, FinancialAlert.read_at.is_(None)).order_by(FinancialAlert.created_at.desc()).limit(50)).all()
    return {"items": [{"id": x.id, "title": x.title, "detail": x.detail, "severity": x.severity, "created_at": x.created_at.isoformat()} for x in rows]}


@router.post("/notifications/{alert_id}/read", status_code=status.HTTP_204_NO_CONTENT)
def read_notification(alert_id: str, user: User = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    item = db.scalar(select(FinancialAlert).where(FinancialAlert.id == alert_id, FinancialAlert.user_id == user.id))
    if item and not item.read_at:
        item.read_at = utcnow()
        db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/assistant/status")
def assistant_status() -> dict[str, Any]:
    configured = bool(os.getenv("OPENAI_API_KEY", "").strip())
    enabled = os.getenv("OPENAI_GENERATIVE_ENABLED", "true").strip().lower() == "true"
    return {
        "generative_available": configured and enabled,
        "generative_configured": configured,
        "generative_reason": "credits_unavailable" if configured and not enabled else (None if configured else "not_configured"),
        "model": os.getenv("OPENAI_MODEL", "gpt-6-luna") if configured and enabled else None,
    }


def _openai_financial_answer(question: str, overview: dict[str, Any], proactive: bool = False) -> tuple[str, str]:
    """Send only aggregated financial indicators; never send transaction descriptions or identity."""
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise ValueError("A IA generativa não está configurada no servidor.")

    actual = overview.get("actual", {})
    planned = overview.get("planned_this_month", {})
    categories = overview.get("expense_by_category", {})
    allowed_categories = {"Moradia", "Alimentação", "Transporte", "Saúde", "Lazer", "Outros"}
    debts = overview.get("debts", [])
    goals = overview.get("goals", [])
    context = {
        "period_through": overview.get("period", {}).get("through"),
        "registered_records_this_month": overview.get("record_coverage", {}),
        "realized_totals_brl": {
            "income": actual.get("income", 0),
            "expenses": actual.get("expenses", 0),
            "savings": actual.get("savings", 0),
            "balance_after_savings": actual.get("balance_after_savings", 0),
        },
        "expense_categories_brl": {name: categories[name] for name in allowed_categories if name in categories},
        "planned_totals_brl": {"income": planned.get("income", 0), "expenses": planned.get("expenses", 0)},
        "goals": [{"target_brl": g.get("target", 0), "saved_brl": g.get("saved", 0)} for g in goals[:12]],
        "debts": [{"balance_brl": d.get("balance", 0), "monthly_interest_pct": d.get("monthly_interest_pct", 0), "minimum_payment_brl": d.get("minimum_payment", 0)} for d in debts[:12]],
        "debt_balance_total_brl": overview.get("debt_balance_total", 0),
    }
    instructions = (
        "Você é a orientação financeira educativa do Equilibra. Responda em português brasileiro simples, com empatia, sem julgamentos e em até 120 palavras. "
        "Use apenas o resumo fornecido; identifique valores como registros do usuário, não como saldo bancário confirmado. "
        "Nunca recomende comprar, vender ou escolher ativos específicos. Não prometa retorno, não invente dados, não trate previsões como realizadas. "
        "Se faltarem informações, diga isso e sugira um registro útil. Para observações proativas, cite explicitamente a quantidade de lançamentos e os números que sustentam o ponto, sem apresentar registros como retrato completo da vida financeira. Faça cálculos simples com precisão e mantenha as respostas somente leitura."
    )
    prompt = json.dumps({"pergunta": question, "resumo_financeiro_agregado": context, "observacao_proativa": proactive}, ensure_ascii=False, allow_nan=False)
    payload = json.dumps({
        "model": os.getenv("OPENAI_MODEL", "gpt-6-luna"),
        "instructions": instructions,
        "input": prompt,
        "store": False,
        "max_output_tokens": 450,
    }).encode("utf-8")
    request = URLRequest(
        "https://api.openai.com/v1/responses", data=payload,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}, method="POST",
    )
    try:
        with urlopen(request, timeout=25) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        error_code = None
        error_type = None
        try:
            provider_error = json.loads(error.read().decode("utf-8")).get("error", {})
            if isinstance(provider_error, dict):
                error_code = provider_error.get("code")
                error_type = provider_error.get("type")
        except (UnicodeDecodeError, json.JSONDecodeError, OSError):
            pass
        diagnostic = error_code or error_type or "sem código"
        logging.warning("O provedor de IA retornou HTTP %s (%s).", error.code, diagnostic)
        if error.code == 429 and error_code in {"insufficient_quota", "credit_balance_exhausted", "billing_hard_limit_reached"}:
            raise RuntimeError("A chave da OpenAI foi aceita, mas a conta da API está sem créditos ou atingiu o limite de gastos. A cobrança da API é separada da assinatura ChatGPT. Ative o faturamento ou ajuste o limite de gastos no painel da OpenAI. As dicas locais continuam disponíveis.") from None
        if error.code == 429 and error_code == "rate_limit_exceeded":
            raise RuntimeError("A IA atingiu um limite temporário de requisições. Aguarde alguns minutos e tente novamente. As dicas locais continuam disponíveis.") from None
        if error.code == 429:
            raise RuntimeError("O provedor limitou esta solicitação (HTTP 429). Confira os créditos e o limite de gastos da API OpenAI; se estiverem ativos, aguarde um pouco e tente novamente. As dicas locais continuam disponíveis.") from None
        if error.code == 401:
            raise RuntimeError("A chave da OpenAI foi recusada. Confira a chave configurada no servidor.") from None
        if error.code == 403:
            raise RuntimeError("O projeto OpenAI não tem acesso ao modelo configurado. Confira as permissões do projeto.") from None
        raise RuntimeError("A IA não conseguiu responder agora. Suas observações locais continuam disponíveis.") from None
    except (URLError, TimeoutError, OSError):
        raise RuntimeError("Não foi possível conectar à IA agora. Tente novamente mais tarde.") from None
    texts = [
        part.get("text", "")
        for item in result.get("output", [])
        if item.get("type") == "message"
        for part in item.get("content", [])
        if part.get("type") == "output_text" and isinstance(part.get("text"), str)
    ]
    answer = "\n".join(text.strip() for text in texts if text.strip())
    if not answer:
        raise RuntimeError("A IA não retornou uma resposta utilizável. Tente novamente.")
    return answer[:4000], os.getenv("OPENAI_MODEL", "gpt-6-luna")


@router.post("/assistant/query")
def assistant_query(body: AssistantQuestion, user: User = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Read-only financial guidance, optionally using a consented generative model."""
    _limited_assistant(user.id)
    import re
    import unicodedata
    q = "".join(c for c in unicodedata.normalize("NFD", body.question.lower()) if unicodedata.category(c) != "Mn")
    overview = _overview(user, db)
    actual, plan = overview["actual"], overview["planned_this_month"]
    answer = "Posso resumir as entradas, despesas, metas e dívidas registradas. Esta orientação usa apenas os dados que você informou e não substitui seu saldo bancário atualizado."
    if any(word in q for word in ("gastei", "despesa", "gastos", "balanco", "saldo do mes")):
        top = next(iter(overview["expense_by_category"].items()), None)
        answer = f"Até {date.fromisoformat(overview['period']['through']).strftime('%d/%m/%Y')}, você registrou R$ {actual['expenses']:.2f} em despesas realizadas e R$ {actual['savings']:.2f} em economias. O saldo de entradas menos despesas e economias registradas é R$ {actual['balance_after_savings']:.2f}."
        if top:
            answer += f" A categoria com maior despesa registrada é {top[0]} (R$ {top[1]:.2f})."
        answer += " Valores previstos não entram nesses totais."
    elif any(word in q for word in ("posso gastar", "disponivel ate", "proximo pagamento", "próximo pagamento")):
        upcoming = overview["next_expected_income"]
        answer = "Não consigo calcular com segurança quanto você pode gastar: o app ainda não tem o saldo atual confirmado de todas as suas contas."
        if upcoming:
            if upcoming["amount_min"] != upcoming["amount_max"]:
                estimate = f"entre R$ {upcoming['amount_min']:.2f} e R$ {upcoming['amount_max']:.2f}"
            else:
                estimate = f"R$ {upcoming['amount']:.2f}"
            answer += f" Há uma entrada prevista de {estimate} em {date.fromisoformat(upcoming['date']).strftime('%d/%m/%Y')} ({upcoming['description']}); ela ainda não foi recebida."
        answer += f" Há R$ {plan['expenses']:.2f} em despesas previstas neste mês. Confira os vencimentos e seu saldo bancário antes de decidir."
    elif any(word in q for word in ("divida", "quitar", "juros")):
        debts = overview["debts"]
        if not debts:
            answer = "Ainda não há dívidas cadastradas. Registre o saldo, a taxa mensal conforme contrato e o pagamento mínimo para eu organizar um cenário. Não vou inferir juros ou condições do credor."
        else:
            target = next((d for d in debts if d["name"].lower() in q), debts[0])
            payment_match = re.search(r"(?:r\$\s*)?([0-9]+(?:[.,][0-9]{1,2})?)\s*(?:por mes|ao mes|mensais)", q)
            payment = float(payment_match.group(1).replace(",", ".")) if payment_match else target["minimum_payment"]
            balance, rate = target["balance"], target["monthly_interest_pct"] / 100
            if payment <= 0 or (rate and payment <= balance * rate):
                answer = f"A parcela de R$ {payment:.2f} não cobre os juros mensais aproximados de R$ {balance*rate:.2f} para {target['name']}. Confira a taxa e as condições do contrato; neste cenário, o saldo não amortiza."
            else:
                remaining, months, interest_paid = balance, 0, 0.0
                while remaining > 0.01 and months < 1200:
                    interest = remaining * rate
                    interest_paid += interest
                    remaining = max(0.0, remaining + interest - payment)
                    months += 1
                answer = f"Estimativa para {target['name']}: com pagamento fixo de R$ {payment:.2f} por mês e juros de {target['monthly_interest_pct']:.4f}% ao mês, o saldo de R$ {balance:.2f} seria quitado em aproximadamente {months} meses; os juros aproximados somariam R$ {interest_paid:.2f}."
                answer += " Simulação simplificada: não considera tarifas, multas, impostos, novas compras ou alteração da taxa. O demonstrativo do credor prevalece."
    elif any(word in q for word in ("meta", "objetivo", "economizar")):
        goals = overview["goals"]
        if goals:
            answer = "Metas cadastradas: " + "; ".join(f"{g['name']}: faltam R$ {max(0,g['target']-g['saved']):.2f} de R$ {g['target']:.2f}" for g in goals) + "."
        else:
            answer = "Você ainda não cadastrou metas. Depois de criar uma meta com prazo e situação atual, posso resumir o valor restante."
    elif any(word in q for word in ("organizar", "orcamento", "planejar")):
        answer = f"Neste mês, os registros mostram R$ {actual['income']:.2f} de entradas, R$ {actual['expenses']:.2f} de despesas realizadas e R$ {plan['expenses']:.2f} em despesas previstas. O saldo após economias registradas é R$ {actual['balance_after_savings']:.2f}. Considere também R$ {overview['debt_balance_total']:.2f} em dívidas cadastradas e confira se os registros estão atualizados."
    elif any(word in q for word in ("investimento", "investir", "acao", "comprar", "vender")):
        answer = "Posso explicar risco, liquidez, volatilidade e diversificação, mas não recomendo compra, venda ou aplicação em ativos específicos. As cotações e métricas disponíveis são históricas e não determinam o que é adequado para você."
    provider_enabled = os.getenv("OPENAI_GENERATIVE_ENABLED", "true").strip().lower() == "true"
    if body.ai_consent and provider_enabled and os.getenv("OPENAI_API_KEY", "").strip():
        try:
            generated, model = _openai_financial_answer(body.question, overview, body.proactive)
            return {"answer": generated, "source": "IA generativa com resumo agregado", "model": model, "model_connected": True, "read_only": True}
        except (RuntimeError, ValueError) as error:
            logging.warning("A orientação generativa falhou; mantendo a resposta local.")
            return {"answer": answer, "source": "regras locais", "model_connected": False, "read_only": True, "warning": str(error)}
    ai_available = provider_enabled and bool(os.getenv("OPENAI_API_KEY", "").strip())
    warning = None
    if body.ai_consent and not ai_available:
        if not provider_enabled:
            warning = "A IA generativa está pausada até que haja créditos disponíveis na API OpenAI. Suas dicas locais continuam ativas."
        else:
            warning = "A IA generativa ainda não foi configurada neste servidor. Esta resposta usa cálculos locais."
    return {"answer": answer, "source": "regras determinísticas do servidor", "model_connected": False, "ai_available": ai_available, "warning": warning, "read_only": True}


@router.delete("/auth/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_session(session_id: str, response: Response, user: User = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    session = db.get(AuthSession, session_id)
    if session and session.user_id == user.id and not session.revoked_at:
        session.revoked_at = utcnow()
        db.commit()
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.delete("/auth/account", status_code=status.HTTP_204_NO_CONTENT)
def delete_account(body: DeleteAccountRequest, response: Response, user: User = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    if not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=403, detail="Senha incorreta. Nenhum dado foi excluído.")
    for model in (FinancialAlert, DebtRecord, InvestmentRecord, GoalRecord, TransactionRecord, SyncState, AuthSession):
        db.execute(delete(model).where(model.user_id == user.id))
    db.execute(delete(User).where(User.id == user.id))
    db.commit()
    _clear_refresh_cookie(response)
    response.status_code = status.HTTP_204_NO_CONTENT
    return response

