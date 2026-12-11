import pytest
from fastapi import HTTPException

import server


def test_market_quotes_are_blocked_in_production_until_source_is_licensed(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    request = server.PortfolioRequest(positions=[{"id": "position-1", "symbol": "PETR4.SA", "quantity": 1}])
    monkeypatch.setattr(server, "_fetch_history", lambda _symbol: pytest.fail("Market provider must not be called in production"))

    with pytest.raises(HTTPException) as error:
        server.analyze_portfolio(request)

    assert error.value.status_code == 503
    assert "fonte com licença adequada" in error.value.detail


def test_health_marks_yfinance_as_noncommercial_local_preview(monkeypatch):
    monkeypatch.delenv("APP_ENV", raising=False)
    local = server.health()
    assert local["market_data"] == "personal/educational preview"
    assert local["market_data_available"] is True

    monkeypatch.setenv("APP_ENV", "production")
    production = server.health()
    assert production["provider"] == "not configured"
    assert "disabled" in production["market_data"]
    assert production["market_data_available"] is False

