"""Local-only market data and portfolio risk service for Equilibra."""
from __future__ import annotations

import math
import os
import re
import threading
import time
import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env", override=False, encoding="utf-8-sig")

import numpy as np
import pandas as pd
import yfinance as yf
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from api import router as account_router
from database import Base, DATABASE_URL, SessionLocal, engine
import models  # noqa: F401 - register SQLAlchemy table metadata
from models import User
from notifications import evaluate_user_alerts
from security import require_secret

CACHE_SECONDS = 15 * 60
_cache: dict[str, tuple[float, pd.Series, str, str]] = {}
_cache_lock = threading.Lock()

app = FastAPI(title="Equilibra local market service", docs_url=None, redoc_url=None)
app.include_router(account_router)
_alert_task: asyncio.Task | None = None


def _scan_all_users() -> None:
    with SessionLocal() as db:
        user_ids = db.query(User.id).filter(User.disabled_at.is_(None)).all()
        for (user_id,) in user_ids:
            try:
                evaluate_user_alerts(db, user_id)
            except Exception:
                db.rollback()
                logging.warning("A análise periódica de alertas falhou para uma conta.")


async def _periodic_alerts() -> None:
    while True:
        try:
            await asyncio.to_thread(_scan_all_users)
        except Exception:
            logging.warning("A tarefa periódica de alertas falhou.")
        await asyncio.sleep(6 * 60 * 60)


@app.on_event("startup")
def initialize_database() -> None:
    """Create tables automatically only for the local SQLite prototype."""
    production = os.getenv("APP_ENV", "development") == "production"
    if production:
        require_secret()
    if production and DATABASE_URL.startswith("sqlite"):
        raise RuntimeError("Produção exige PostgreSQL; SQLite é apenas para desenvolvimento local.")
    if production and os.getenv("DB_AUTO_CREATE", "false").lower() == "true":
        raise RuntimeError("Em produção, aplique migrações Alembic antes de iniciar a API.")
    if not production and DATABASE_URL.startswith("sqlite") and os.getenv("DB_AUTO_CREATE", "true").lower() == "true":
        Base.metadata.create_all(bind=engine)


@app.on_event("startup")
async def start_periodic_alerts() -> None:
    global _alert_task
    _alert_task = asyncio.create_task(_periodic_alerts())


@app.on_event("shutdown")
async def stop_periodic_alerts() -> None:
    if _alert_task:
        _alert_task.cancel()
        try:
            await _alert_task
        except asyncio.CancelledError:
            pass


@app.middleware("http")
async def security_headers_and_body_limit(request: Request, call_next):
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > 2_500_000:
        return Response(content='{"detail":"Solicitação acima do limite permitido."}', status_code=413, media_type="application/json")
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    if os.getenv("APP_ENV", "development") == "production":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


class Position(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    symbol: str = Field(min_length=1, max_length=20)
    quantity: float = Field(gt=0, le=1_000_000_000)


class PortfolioRequest(BaseModel):
    positions: list[Position] = Field(min_length=1, max_length=20)


def _normalize_series(series: pd.Series) -> pd.Series:
    index = pd.DatetimeIndex(pd.to_datetime(series.index))
    if index.tz is not None:
        index = index.tz_localize(None)
    index = index.normalize()
    result = pd.Series(pd.to_numeric(series, errors="coerce").to_numpy(), index=index)
    result = result[~result.index.duplicated(keep="last")].dropna().sort_index()
    return result.astype(float)


def _fetch_history(symbol: str) -> tuple[pd.Series, str, str]:
    now = time.monotonic()
    with _cache_lock:
        cached = _cache.get(symbol)
        if cached and cached[0] > now:
            return cached[1].copy(), cached[2], cached[3]

    ticker = yf.Ticker(symbol)
    history = ticker.history(
        period="1y", interval="1d", auto_adjust=True, actions=False,
        timeout=20, raise_errors=True,
    )
    if history.empty or "Close" not in history:
        raise ValueError("Sem histórico diário disponível para este ticker.")

    close = _normalize_series(history["Close"])
    if close.empty:
        raise ValueError("O provedor não retornou preços válidos para este ticker.")

    metadata: dict[str, Any] = {}
    try:
        metadata = ticker.history_metadata or {}
    except Exception:
        pass
    currency = str(metadata.get("currency") or "").upper()
    if not currency:
        try:
            currency = str(ticker.fast_info.get("currency") or "").upper()
        except Exception:
            pass
    if not currency and symbol.upper().endswith(".SA"):
        currency = "BRL"
    if not currency:
        raise ValueError("Não foi possível identificar a moeda deste ativo.")

    quote_date = close.index[-1].strftime("%Y-%m-%d")
    with _cache_lock:
        _cache[symbol] = (time.monotonic() + CACHE_SECONDS, close.copy(), currency, quote_date)
    return close, currency, quote_date


def _fx_series(currency: str) -> pd.Series:
    if currency == "BRL":
        return pd.Series(dtype=float)
    fx_symbol = "BRL=X" if currency == "USD" else f"{currency}BRL=X"
    values, _, _ = _fetch_history(fx_symbol)
    if values.empty:
        raise ValueError(f"Não foi possível obter a conversão {currency}/BRL.")
    return values


def _to_brl(prices: pd.Series, currency: str) -> tuple[pd.Series, float]:
    if currency == "BRL":
        return prices, 1.0
    fx = _fx_series(currency)
    aligned = fx.reindex(prices.index, method="ffill")
    converted = (prices * aligned).dropna()
    if converted.empty or not math.isfinite(float(aligned.iloc[-1])):
        raise ValueError(f"Não foi possível converter {currency} para BRL.")
    return converted, float(aligned.iloc[-1])


@app.get("/")
def home() -> FileResponse:
    return FileResponse(ROOT / "index.html", media_type="text/html; charset=utf-8")


@app.get("/api/health")
def health() -> dict[str, Any]:
    if os.getenv("APP_ENV", "local").strip().lower() == "production":
        return {"status": "ok", "provider": "not configured", "market_data": "disabled pending licensed provider", "market_data_available": False, "service": "production"}
    return {"status": "ok", "provider": "Yahoo Finance through yfinance", "market_data": "personal/educational preview", "market_data_available": True, "service": "local-only"}


@app.post("/api/market/portfolio")
def analyze_portfolio(request: PortfolioRequest) -> dict[str, Any]:
    if os.getenv("APP_ENV", "local").strip().lower() == "production":
        raise HTTPException(status_code=503, detail="Cotações externas estão desativadas no modo de produção até que uma fonte com licença adequada seja contratada e revisada.")
    positions = request.positions
    symbols = sorted({p.symbol.strip().upper() for p in positions})
    invalid = [s for s in symbols if not re.fullmatch(r"[A-Z0-9.^=_-]{1,20}", s)]
    if invalid:
        raise HTTPException(status_code=422, detail=f"Ticker inválido: {invalid[0]}")

    histories: dict[str, tuple[pd.Series, str, str]] = {}
    errors: list[dict[str, str]] = []
    with ThreadPoolExecutor(max_workers=min(4, len(symbols))) as pool:
        futures = {pool.submit(_fetch_history, symbol): symbol for symbol in symbols}
        for future in as_completed(futures):
            symbol = futures[future]
            try:
                histories[symbol] = future.result()
            except Exception:
                errors.append({"symbol": symbol, "message": "Ticker indisponível ou sem histórico suficiente."})

    converted: dict[str, pd.Series] = {}
    positions_out: list[dict[str, Any]] = []
    quote_rows: dict[str, dict[str, Any]] = {}
    conversion_errors: set[str] = set()
    for symbol, (prices, currency, quote_date) in histories.items():
        try:
            prices_brl, fx_rate = _to_brl(prices, currency)
            converted[symbol] = prices_brl
            quote_rows[symbol] = {
                "symbol": symbol,
                "currency": currency,
                "price": round(float(prices.iloc[-1]), 6),
                "price_brl": round(float(prices_brl.iloc[-1]), 6),
                "fx_to_brl": round(fx_rate, 6),
                "quote_date": quote_date,
            }
        except Exception:
            conversion_errors.add(symbol)
            errors.append({"symbol": symbol, "message": "Cotação obtida, mas conversão para BRL indisponível."})

    for position in positions:
        symbol = position.symbol.strip().upper()
        quote = quote_rows.get(symbol)
        positions_out.append({
            "id": position.id,
            "symbol": symbol,
            "quantity": position.quantity,
            "currency": quote["currency"] if quote else None,
            "price": quote["price"] if quote else None,
            "price_brl": quote["price_brl"] if quote else None,
            "value_brl": round(quote["price_brl"] * position.quantity, 2) if quote else None,
            "quote_date": quote["quote_date"] if quote else None,
            "status": "ok" if quote else "unavailable",
        })

    risk: dict[str, Any] | None = None
    history_out: list[dict[str, Any]] = []
    usable = {symbol: series for symbol, series in converted.items() if symbol not in conversion_errors}
    if usable:
        frame = pd.concat({symbol: series for symbol, series in usable.items()}, axis=1).sort_index().ffill().dropna()
        quantities = {symbol: sum(p.quantity for p in positions if p.symbol.strip().upper() == symbol) for symbol in usable}
        portfolio_value = sum(frame[symbol] * quantity for symbol, quantity in quantities.items())
        portfolio_value = portfolio_value.replace([np.inf, -np.inf], np.nan).dropna()
        if len(portfolio_value) >= 2 and portfolio_value.iloc[0] > 0:
            indexed = portfolio_value / portfolio_value.iloc[0] * 100
            daily_returns = portfolio_value.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
            drawdown = (portfolio_value / portfolio_value.cummax() - 1).min()
            if len(daily_returns) >= 30:
                q05 = float(daily_returns.quantile(0.05))
                var95 = max(0.0, -q05 * 100)
                tail = daily_returns[daily_returns <= q05]
                cvar95 = max(0.0, -float(tail.mean()) * 100) if not tail.empty else var95
                volatility = float(daily_returns.std(ddof=1) * math.sqrt(252) * 100)
            else:
                var95 = cvar95 = volatility = None
            latest_values = {symbol: float(frame[symbol].iloc[-1] * quantities[symbol]) for symbol in usable}
            total_value = sum(latest_values.values())
            top_symbol = max(latest_values, key=latest_values.get)
            asset_returns = frame.pct_change().dropna(how="all")
            corr = asset_returns.corr().to_numpy(dtype=float)
            off_diagonal = corr[np.triu_indices_from(corr, k=1)] if corr.shape[0] > 1 else np.array([])
            avg_corr = float(np.nanmean(off_diagonal)) if off_diagonal.size and np.isfinite(off_diagonal).any() else None
            risk = {
                "annualized_volatility_pct": round(volatility, 2) if volatility is not None else None,
                "max_drawdown_pct": round(abs(float(drawdown)) * 100, 2),
                "historical_var_95_daily_pct": round(var95, 2) if var95 is not None else None,
                "historical_cvar_95_daily_pct": round(cvar95, 2) if cvar95 is not None else None,
                "top_symbol": top_symbol,
                "top_weight_pct": round(latest_values[top_symbol] / total_value * 100, 2) if total_value else None,
                "average_pair_correlation": round(avg_corr, 2) if avg_corr is not None else None,
                "observations": int(len(daily_returns)),
                "quoted_value_brl": round(total_value, 2),
                "period_start": portfolio_value.index[0].strftime("%Y-%m-%d"),
                "period_end": portfolio_value.index[-1].strftime("%Y-%m-%d"),
            }
            stride = max(1, len(indexed) // 100)
            history_out = [
                {"date": day.strftime("%Y-%m-%d"), "index": round(float(value), 3)}
                for day, value in indexed.iloc[::stride].items()
            ]
            if history_out and history_out[-1]["date"] != indexed.index[-1].strftime("%Y-%m-%d"):
                history_out.append({"date": indexed.index[-1].strftime("%Y-%m-%d"), "index": round(float(indexed.iloc[-1]), 3)})

    warnings = []
    if risk and risk["observations"] < 30:
        warnings.append("Menos de 30 retornos diários disponíveis; métricas de volatilidade e VaR não foram estimadas.")
    if len(positions_out) > len(usable):
        warnings.append("Alguns ativos não entraram na análise por falta de cotação ou conversão para BRL.")
    if risk:
        warnings.append("A série histórica mantém as quantidades atuais constantes e não representa compras, vendas, aportes ou o retorno pessoal da carteira.")

    return {
        "provider": "Yahoo Finance via yfinance",
        "as_of_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "quote_mode": "daily-history",
        "positions": positions_out,
        "risk": risk,
        "history": history_out,
        "errors": errors,
        "warnings": warnings,
    }
