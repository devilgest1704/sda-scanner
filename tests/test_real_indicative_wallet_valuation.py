from datetime import datetime, timezone

import pytest

import real_bot_views as views
import real_accounting_health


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
        "blockchain_range": {"latest_block": 12345},
        "bot_reconciliation_status": "COMPLETE",
        "validation": {"native_balance_verified": True},
        "wallet_valuation": {"wallet_assets": assets},
        "open_positions": [{"token": TOKEN, "symbol": "BOT", "quantity": "5"}],
    }



def _health(accounting, *, status="COMPLETE", bot_status="COMPLETE", latest="COMPLETE"):
    generated = accounting["generated_at"]
    return {
        "schema_version": 1,
        "status": status,
        "snapshot_sha256": real_accounting_health.snapshot_digest(accounting),
        "snapshot_generated_at": generated,
        "last_verified_generated_at": generated,
        "last_verified_block": 12345,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "bot_reconciliation_status": bot_status,
        "latest_rebuild_status": latest,
    }


def test_indicative_wallet_and_bot_scopes_are_independent_and_use_spot_marks_only():
    assets = [
        _asset(TOKEN, "BOT", "MIXED", "10", "2", "20", bot_owned_quantity="5", non_bot_quantity="5", non_bot_category="MANUAL"),
        _asset(EXTERNAL, "MANUAL", "EXTERNAL", "4", "3", "12"),
        _asset(WSDA, "WSDA", "WSDA", "0.5", "1", "0.5"),
        _asset("0x" + "4" * 40, "ZERO", "EXTERNAL", "100", "9", "900",
               user_zero_value_classified=True),
    ]
    accounting = _accounting(assets)
    result = views._indicative_portfolio_valuation(
        accounting, [{"token": TOKEN, "symbol": "BOT", "amount": "5"}], _health(accounting)
    )
    assert result["full_wallet_value"] == pytest.approx(132.5)
    assert result["bot_portfolio_value"] == pytest.approx(110.5)
    assert result["full_wallet_complete"] is True
    assert result["bot_portfolio_complete"] is True
    assert result["unpriced_assets"] == []


def test_duplicate_wallet_asset_is_counted_once_and_marks_scope_partial():
    assets = [
        _asset(TOKEN, "BOT", "MIXED", "10", "2", "20", bot_owned_quantity="5", non_bot_quantity="5", non_bot_category="MANUAL"),
        _asset(EXTERNAL, "MANUAL", "EXTERNAL", "4", "3", "12"),
        _asset(EXTERNAL, "MANUAL_DUPLICATE", "EXTERNAL", "4", "99", "396"),
        _asset(WSDA, "WSDA", "WSDA", "0.5", "1", "0.5"),
    ]
    accounting = _accounting(assets)
    result = views._indicative_portfolio_valuation(
        accounting, [{"token": TOKEN, "symbol": "BOT", "amount": "5"}], _health(accounting)
    )
    assert result["full_wallet_value"] == pytest.approx(132.5)
    assert result["full_wallet_complete"] is False
    assert result["unpriced_assets"] == ["MANUAL_DUPLICATE"]
    assert result["bot_portfolio_value"] == pytest.approx(110.5)


def test_manual_position_is_not_added_to_bot_portfolio():
    assets = [
        _asset(TOKEN, "BOT", "MIXED", "10", "2", "20", bot_owned_quantity="5", non_bot_quantity="5", non_bot_category="MANUAL"),
        _asset(EXTERNAL, "MANUAL", "EXTERNAL", "4", "3", "12"),
        _asset(WSDA, "WSDA", "WSDA", "0.5", "1", "0.5"),
    ]
    accounting = _accounting(assets)
    positions = [
        {"token": TOKEN, "symbol": "BOT", "amount": "5", "source": "BOT"},
        {"token": EXTERNAL, "symbol": "MANUAL", "amount": "4", "source": "MANUAL"},
    ]
    result = views._indicative_portfolio_valuation(accounting, positions, _health(accounting))
    assert result["full_wallet_value"] == pytest.approx(132.5)
    assert result["bot_portfolio_value"] == pytest.approx(110.5)
    assert result["bot_positions_total_count"] == 1
    assert result["bot_portfolio_complete"] is True
    assert result["bot_position_values"] == {TOKEN: 10.0}


def test_sell_quote_cannot_fill_missing_indicative_price():
    assets = [
        _asset(TOKEN, "BOT", "MIXED", "10", None, None, bot_owned_quantity="5", non_bot_quantity="5", non_bot_category="MANUAL"),
        _asset(WSDA, "WSDA", "WSDA", "0.5", "1", "0.5"),
    ]
    assets[0]["value_sda"] = "9999"
    accounting = _accounting(assets)
    result = views._indicative_portfolio_valuation(
        accounting, [{"token": TOKEN, "symbol": "BOT", "amount": "5"}], _health(accounting)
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
    accounting = _accounting(assets)
    result = views._indicative_portfolio_valuation(
        accounting, [{"token": TOKEN, "symbol": "BOT", "amount": "5"}], _health(accounting)
    )
    assert result["full_wallet_complete"] is False
    assert result["bot_portfolio_complete"] is False
    assert "BOT" in result["unpriced_assets"]

def test_verified_snapshot_remains_valued_when_latest_ledger_rebuild_fails():
    assets = [
        _asset(TOKEN, "BOT", "MIXED", "10", "2", "20", bot_owned_quantity="5", non_bot_quantity="5", non_bot_category="MANUAL"),
        _asset(WSDA, "WSDA", "WSDA", "0.5", "1", "0.5"),
    ]
    accounting = _accounting(assets)
    health = _health(accounting, status="DEGRADED", latest="FAILED")
    result = views._indicative_portfolio_valuation(
        accounting, [{"token": TOKEN, "symbol": "BOT", "amount": "5"}], health
    )
    assert result["snapshot_verified"] is True
    assert result["snapshot_current"] is False
    assert result["full_wallet_value"] == pytest.approx(120.5)
    assert result["full_wallet_complete"] is True
    assert result["native_balance_verified"] is True
    assert result["native_balance_sda"] == pytest.approx(100.0)
    assert result["bot_portfolio_value"] == pytest.approx(110.5)
    assert result["bot_portfolio_complete"] is True


def test_indicative_snapshot_hash_mismatch_fails_closed():
    assets = [
        _asset(TOKEN, "BOT", "MIXED", "10", "2", "20", bot_owned_quantity="5", non_bot_quantity="5", non_bot_category="MANUAL"),
        _asset(WSDA, "WSDA", "WSDA", "0.5", "1", "0.5"),
    ]
    accounting = _accounting(assets)
    health = _health(accounting)
    health["snapshot_sha256"] = "0" * 64
    result = views._indicative_portfolio_valuation(
        accounting, [{"token": TOKEN, "symbol": "BOT", "amount": "5"}], health
    )
    assert result["snapshot_current"] is False
    assert result["full_wallet_value"] is None
    assert result["native_balance_verified"] is False




def test_full_wallet_remains_valued_when_bot_ledger_is_incomplete():
    assets = [
        _asset(TOKEN, "BOT", "MIXED", "10", "2", "20", bot_owned_quantity="5", non_bot_quantity="5", non_bot_category="MANUAL"),
        _asset(WSDA, "WSDA", "WSDA", "0.5", "1", "0.5"),
    ]
    accounting = _accounting(assets)
    accounting["bot_reconciliation_status"] = "INCOMPLETE"
    health = _health(accounting, status="DEGRADED", bot_status="INCOMPLETE", latest="FAILED")
    result = views._indicative_portfolio_valuation(
        accounting, [{"token": TOKEN, "symbol": "BOT", "amount": "5"}], health
    )
    assert result["snapshot_verified"] is True
    assert result["snapshot_current"] is False
    assert result["full_wallet_value"] == pytest.approx(120.5)
    assert result["full_wallet_complete"] is True
    assert result["bot_portfolio_value"] is None
    assert result["bot_portfolio_complete"] is False


def test_stale_verified_snapshot_fails_closed_even_with_matching_hash():
    assets = [
        _asset(TOKEN, "BOT", "MIXED", "10", "2", "20", bot_owned_quantity="5", non_bot_quantity="5", non_bot_category="MANUAL"),
        _asset(WSDA, "WSDA", "WSDA", "0.5", "1", "0.5"),
    ]
    accounting = _accounting(assets)
    accounting["generated_at"] = "2020-01-01T00:00:00+00:00"
    health = _health(accounting, status="DEGRADED", latest="FAILED")
    result = views._indicative_portfolio_valuation(
        accounting, [{"token": TOKEN, "symbol": "BOT", "amount": "5"}], health
    )
    assert result["snapshot_current"] is False
    assert result["full_wallet_value"] is None
    assert result["native_balance_verified"] is False
