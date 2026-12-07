"""Deduplicated, data-grounded financial alerts; no language model is involved."""
from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models import FinancialAlert, TransactionRecord, utcnow

LOCAL_TZ = ZoneInfo("America/Sao_Paulo")


def local_today() -> date:
    return datetime.now(LOCAL_TZ).date()


def _month_start(value: date) -> date:
    return value.replace(day=1)


def _previous_month(value: date) -> date:
    return (value.replace(day=1) - timedelta(days=1)).replace(day=1)


def evaluate_user_alerts(db: Session, user_id: str) -> int:
    """Persist due, overdue, deficit, and unusual-spend signals exactly once."""
    today = local_today()
    transactions = db.scalars(select(TransactionRecord).where(TransactionRecord.user_id == user_id)).all()
    candidates: list[tuple[str, str, str, str]] = []
    for item in transactions:
        if item.status != "planned":
            continue
        days = (item.date - today).days
        if days < 0:
            candidates.append((f"overdue:{item.id}:{item.date.isoformat()}",
                "Movimentação prevista em atraso", f"{item.description}: {item.amount:.2f} previsto para {item.date.strftime('%d/%m/%Y')} ainda está marcado como pendente.", "warning"))
        elif days <= 3:
            candidates.append((f"due:{item.id}:{item.date.isoformat()}",
                "Movimentação próxima do vencimento", f"{item.description}: {item.amount:.2f} previsto para {item.date.strftime('%d/%m/%Y')}.", "info"))

    month_start = _month_start(today)
    current = [t for t in transactions if month_start <= (t.realized_date or t.date) <= today and t.status == "realized"]
    income = sum(float(t.amount) for t in current if t.type == "income")
    expenses = sum(float(t.amount) for t in current if t.type == "expense")
    savings = sum(float(t.amount) for t in current if t.type == "saving")
    if income > 0 and expenses + savings > income:
        candidates.append((f"deficit:{today:%Y-%m}", "Saídas acima das entradas registradas",
            f"Até hoje, foram registrados {expenses+savings:.2f} em despesas e economias diante de {income:.2f} em entradas. Confira se os registros estão completos.", "warning"))

    current_by_category: dict[str, float] = defaultdict(float)
    for item in current:
        if item.type == "expense":
            current_by_category[item.category] += float(item.amount)
    baseline_months = [_previous_month(month_start), _previous_month(_previous_month(month_start)), _previous_month(_previous_month(_previous_month(month_start)))]
    for category, spent in current_by_category.items():
        same_period: list[float] = []
        for period in baseline_months:
            next_month = (period.replace(day=28) + timedelta(days=4)).replace(day=1)
            end_day = min(today.day, (next_month - timedelta(days=1)).day)
            start, end = period, period.replace(day=end_day)
            value = sum(float(t.amount) for t in transactions if t.type == "expense" and t.status == "realized" and t.category == category and start <= (t.realized_date or t.date) <= end)
            same_period.append(value)
        observed = [value for value in same_period if value > 0]
        if len(observed) >= 2:
            baseline = sum(observed) / len(observed)
            if spent >= baseline * 1.3 and spent - baseline >= 100:
                candidates.append((f"spend-rise:{today:%Y-%m}:{category}", "Despesa acima do padrão recente",
                    f"{category}: {spent:.2f} registrados neste mês até hoje; a média do mesmo intervalo dos últimos meses disponíveis foi {baseline:.2f}.", "info"))

    created = 0
    active_keys = {candidate[0] for candidate in candidates}
    open_rows = db.scalars(select(FinancialAlert).where(FinancialAlert.user_id == user_id,
        FinancialAlert.read_at.is_(None))).all()
    resolved = False
    for item in open_rows:
        if item.event_key.startswith(("overdue:", "due:", "deficit:", "spend-rise:")) and item.event_key not in active_keys:
            item.read_at = utcnow()
            resolved = True
    for key, title, detail, severity in candidates:
        exists = db.scalar(select(FinancialAlert.id).where(FinancialAlert.user_id == user_id, FinancialAlert.event_key == key))
        if exists:
            continue
        try:
            with db.begin_nested():
                db.add(FinancialAlert(id=str(uuid.uuid4()), user_id=user_id, event_key=key,
                    title=title, detail=detail[:1000], severity=severity, created_at=utcnow()))
                db.flush()
            created += 1
        except IntegrityError:
            # Another worker may have created this idempotent event at the same time.
            continue
    if created or resolved:
        db.commit()
    return created
