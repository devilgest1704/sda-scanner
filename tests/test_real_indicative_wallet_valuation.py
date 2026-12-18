from datetime import datetime, timezone

import pytest

import real_bot_views as views


TOKEN = "0x" + "1" * 40
EXTERNAL = "0x" + "2" * 40
WSDA = "0x" + "3" * 40


def _asset(token, symbol, category, quantity, price=None, value=None, **extra):
    row = {
        "contract": token, "token": symbol, "category": category,
        "quantity": str(quantity), "balance_verified": True, "decimals_verified": True,
        "spot_mark_price_sda": str(price) if price is not None else None,
        "spot_mark_value_sda": str(value) if value is not None else None,
    }
    row.update(extra)
    return row


def _accounting(assets):
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "native_balance_sda": "100",
        "bot_reconciliation_status": "COMPLETE",
        "validation": {"native_balance_verified": True},
        "wallet_valuation": {"wallet_assets": assets},
        "open_positions": [{"token": TOKEN, "symbol": "BOT", "quantity": "5"}],
    }


def test_indicative_wallet_and_bot_scopes_are_independent_and_use_spot_marks_only():
    assets = [
        _asset(TOKEN, "BOT", "BOT", "10", "2", "20"),
        _asset(EXTERNAL, "MANUAL", "EXTERNAL", "4", "3", "12"),
        _asset(WSDA, "WSDA", "WSDA", "0.5", "1", "0.5"),
        _asset("0x" + "4" * 40, "ZERO", "EXTERNAL", "100", "9", "900",
               user_zero_value_classified=True),
    ]
    result = views._indicative_portfolio_valuation(
        _accounting(assets), [{"token": TOKEN, "symbol": "BOT", "amount": "5"}], True
    )
    assert result["full_wallet_value"] == pytest.approx(132.5)
    assert result["bot_portfolio_value"] == pytest.approx(110.5)
    assert result["full_wallet_complete"] is True
    assert result["bot_portfolio_complete"] is True
    assert result["unpriced_assets"] == []


def test_sell_quote_cannot_fill_missing_indicative_price():
    assets = [
        _asset(TOKEN, "BOT", "BOT", "10", None, None),
        _asset(WSDA, "WSDA", "WSDA", "0.5", "1", "0.5"),
    ]
    assets[0]["value_sda"] = "9999"
    result = views._indicative_portfolio_valuation(
        _accounting(assets), [{"token": TOKEN, "symbol": "BOT", "amount": "5"}], True
    )
    assert result["full_wallet_value"] == pytest.approx(100.5)
    assert result["bot_portfolio_value"] == pytest.approx(100.5)
    assert result["full_wallet_complete"] is False
    assert result["bot_portfolio_complete"] is False
    assert "BOT" in result["unpriced_assets"]


def test_stale_indicative_mark_is_not_presented_as_current():
    assets = [
        _asset(TOKEN, "BOT", "BOT", "10", "2", "20",
               spot_mark_timestamp="2020-01-01T00:00:00Z"),
        _asset(WSDA, "WSDA", "WSDA", "0.5", "1", "0.5"),
    ]
    result = views._indicative_portfolio_valuation(
        _accounting(assets), [{"token": TOKEN, "symbol": "BOT", "amount": "5"}], True
    )
    assert result["full_wallet_complete"] is False
    assert result["bot_portfolio_complete"] is False
    assert "BOT" in result["unpriced_assets"]
