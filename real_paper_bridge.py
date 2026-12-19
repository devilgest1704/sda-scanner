"""REAL wallet reconciliation and SELL V2 bridge. REAL BUY signals are independent."""
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

STATE_FILE = Path("real_paper_bridge_state.json")
EVENTS_FILE = Path("real_paper_bridge_events.json")
REAL_LIMIT_ERRORS = (
    "Maximum real open positions reached",
    "Real trading capital cap",
    "Daily real-trading loss limit reached",
)

SELL_ACTIONS = {"SELL_DECISION", "SELL_RECOVERY", "MANUAL_SELL_RECONCILIATION", "ACCOUNTING_REPAIR",
                "DUST_RECONCILIATION"}
SELL_ERROR_STATUSES = {
    "ERROR", "FAILED", "DROPPED", "QUOTE_FAILED", "SWAP_REVERTED", "APPROVAL_REVERTED",
    "BROADCAST_PREPARATION_FAILED", "PRE_BROADCAST_ABORTED", "ACCOUNTING_UNVERIFIED",
    "UNWRAP_FAILED", "UNWRAP_DROPPED",
}
SELL_QUARANTINE_STATUSES = {"QUARANTINED", "SELL_QUARANTINED"}
SELL_PENDING_STATUSES = {
    "PENDING_CONFIRMATION", "UNKNOWN", "SELL_BACKOFF", "SELL_INTENT_PENDING",
    "ALLOWANCE_NOT_CONFIRMED", "UNWRAP_DEFERRED", "INTENT_ALREADY_EXISTS", "DRY_RUN",
}


SELL_UNVERIFIED_STATUSES = {
    "INVALID_POSITION_BASIS", "PRICE_TIMESTAMP_INVALID", "PRE_MIGRATION_PRICE",
    "SELL_MANAGEMENT_DISABLED",
}
SELL_DEGRADED_STATUSES = {
    "PRICE_UNAVAILABLE", "SELL_INTENT_PENDING", "PENDING_CONFIRMATION", "UNKNOWN",
    "SELL_BACKOFF", "ALLOWANCE_NOT_CONFIRMED", "UNWRAP_DEFERRED", "INTENT_ALREADY_EXISTS",
}


def _sell_failure_category(status, error=None):
    status = str(status or "").upper()
    if status == "PRICE_UNAVAILABLE":
        return "MARKET_PRICE_UNAVAILABLE"
    if status == "INVALID_POSITION_BASIS":
        return "COST_BASIS_UNVERIFIED"
    if status == "BROADCAST_PREPARATION_FAILED" or "approval signing failed" in str(error or "").lower():
        return "SELL_EXECUTION_PREPARATION_FAILED"
    if status == "PRICE_TIMESTAMP_INVALID":
        return "INVALID_PRICE_TIMESTAMP"
    if status == "PRE_MIGRATION_PRICE":
        return "PRE_MIGRATION_OBSERVATION"
    if status == "SELL_MANAGEMENT_DISABLED":
        return "SELL_MANAGEMENT_DISABLED"
    if status in {"SELL_INTENT_PENDING", "PENDING_CONFIRMATION", "UNKNOWN", "SELL_BACKOFF",
                  "ALLOWANCE_NOT_CONFIRMED", "UNWRAP_DEFERRED", "INTENT_ALREADY_EXISTS"}:
        return "PENDING_SELL_INTENT"
    if status == "ERROR":
        detail = str(error or "").lower()
        return "RPC_READ_TIMEOUT" if "readtimeout" in detail or "timeout" in detail else "POSITION_EVALUATION_ERROR"
    return None


def _wallet_balance_verified(status):
    return str(status or "").upper() in {
        "UNCHANGED", "WALLET_EXCESS_IGNORED", "MANUAL_RECONCILED",
        "CLOSED_MANUAL_RECONCILED", "DUST_RECONCILED",
    }


def sell_health(actions, positions=None):
    """Report coverage only when every open position has valid wallet, price and basis evidence."""
    rows = [a for a in actions if isinstance(a, dict) and a.get("action") in SELL_ACTIONS]
    statuses = [str(a.get("status") or "") for a in rows]
    errors = [a for a in rows if str(a.get("status") or "") in SELL_ERROR_STATUSES]
    counts = {}
    for status in statuses:
        counts[status] = counts.get(status, 0) + 1
    attempted_tokens = {str(a.get("token")).lower() for a in rows if a.get("token")}
    evaluated_tokens = {
        str(a.get("token")).lower() for a in rows
        if a.get("token") and a.get("failure_category") in {None, "SELL_EXECUTION_PREPARATION_FAILED"}
        and _wallet_balance_verified(a.get("wallet_verification_status"))
    }
    expected_tokens = {
        str(token).lower() for token, position in (positions or {}).items()
        if isinstance(position, dict)
    }
    missing_tokens = sorted(expected_tokens - attempted_tokens)
    skipped_tokens = sorted(expected_tokens - evaluated_tokens)
    unverified_rows = [
        a for a in rows
        if str(a.get("status") or "").upper() in SELL_UNVERIFIED_STATUSES
        or a.get("failure_category") in {"COST_BASIS_UNVERIFIED", "INVALID_PRICE_TIMESTAMP",
                                         "PRE_MIGRATION_OBSERVATION", "WALLET_BALANCE_UNVERIFIED",
                                         "GLOBAL_SELL_STAGE_FAILURE", "REAL_LEDGER_WRITE_FAILED"}
        or (a.get("action") == "SELL_DECISION" and not _wallet_balance_verified(a.get("wallet_verification_status")) )
    ]
    degraded_rows = [
        a for a in rows
        if str(a.get("status") or "").upper() in SELL_ERROR_STATUSES | SELL_QUARANTINE_STATUSES
        or str(a.get("status") or "").upper() in SELL_DEGRADED_STATUSES
        or a.get("failure_category") == "SELL_EXECUTION_PREPARATION_FAILED"
    ]
    if unverified_rows or missing_tokens:
        protection_status = "UNVERIFIED"
        health = "SELL_UNVERIFIED"
    elif errors:
        protection_status = "DEGRADED"
        health = "SELL_ERROR"
    elif any(s in SELL_QUARANTINE_STATUSES for s in statuses):
        protection_status = "DEGRADED"
        health = "SELL_QUARANTINED"
    elif any(s in SELL_PENDING_STATUSES for s in statuses):
        protection_status = "DEGRADED"
        health = "SELL_PENDING"
    elif degraded_rows:
        protection_status = "DEGRADED"
        health = "SELL_DEGRADED"
    elif any(s == "CONFIRMED" for s in statuses):
        protection_status = "ACTIVE"
        health = "SELL_EXECUTED"
    else:
        protection_status = "ACTIVE"
        health = "SELL_HOLD"
    return {
        "health": health, "protection_status": protection_status,
        "evaluated": len(evaluated_tokens), "attempted": len(attempted_tokens),
        "positions_total": len(expected_tokens), "positions_skipped": len(skipped_tokens),
        "skipped_tokens": skipped_tokens, "missing_tokens": missing_tokens,
        "status_counts": counts,
        "errors": [{"token": a.get("token"), "symbol": a.get("symbol"),
                    "status": a.get("status"), "error": a.get("error") or a.get("failure_code")}
                   for a in errors][:20],
        "unverified": [{"token": a.get("token"), "status": a.get("status"),
                        "failure_category": a.get("failure_category")}
                       for a in unverified_rows][:20],
        "at": _now(),
    }

def _now():
    return datetime.now(timezone.utc).isoformat()


def _safe_save_real_state(real_trader, state, wallet_sync, actions):
    try:
        real_trader.save_state(state)
        return True
    except Exception as exc:  # noqa: BLE001 - keep existing-position SELL management alive
        wallet_sync["ok"] = False
        wallet_sync["syncStatus"] = "DEGRADED"
        wallet_sync["syncError"] = f"REAL ledger write failed: {type(exc).__name__}: {str(exc)[:240]}"
        actions.append({"action": "WALLET_RECONCILIATION", "status": "FAILED",
                        "error": wallet_sync["syncError"], "at": _now()})
        return False


def _wallet_sync_summary(sync_result, real_trader):
    try:
        persisted = real_trader.load_state()
    except Exception:  # noqa: BLE001 - diagnostics must not stop independent SELL processing
        persisted = {}
    return {
        "syncStatus": sync_result.get("syncStatus") or persisted.get("syncStatus") or "UNKNOWN",
        "botWalletSyncStatus": sync_result.get("botWalletSyncStatus") or persisted.get("botWalletSyncStatus") or sync_result.get("syncStatus") or persisted.get("syncStatus") or "UNKNOWN",
        "botWalletSyncError": sync_result.get("botWalletSyncError") if "botWalletSyncStatus" in sync_result else persisted.get("botWalletSyncError"),
        "fullWalletSyncStatus": sync_result.get("fullWalletSyncStatus") or persisted.get("fullWalletSyncStatus") or "UNKNOWN",
        "fullWalletSyncError": sync_result.get("fullWalletSyncError") or persisted.get("fullWalletSyncError"),
        "lastSyncAttemptAt": sync_result.get("lastSyncAttemptAt") or persisted.get("lastSyncAttemptAt"),
        "lastSuccessfulWalletSync": sync_result.get("lastSuccessfulWalletSync") or persisted.get("lastSuccessfulWalletSync"),
        "lastSuccessfulBotWalletSync": sync_result.get("lastSuccessfulBotWalletSync") or persisted.get("lastSuccessfulBotWalletSync"),
        "lastBlockchainSnapshotGeneratedAt": sync_result.get("lastBlockchainSnapshotGeneratedAt") or persisted.get("lastBlockchainSnapshotGeneratedAt"),
        "lastBlockchainSnapshotSha256": sync_result.get("lastBlockchainSnapshotSha256") or persisted.get("lastBlockchainSnapshotSha256"),
        "lastBlockchainSnapshotBlock": sync_result.get("lastBlockchainSnapshotBlock") or persisted.get("lastBlockchainSnapshotBlock"),
        "lastSuccessfulReconciliation": sync_result.get("lastSuccessfulReconciliation") or persisted.get("lastSuccessfulReconciliation"),
        "lastBlockchainDataAt": sync_result.get("lastBlockchainDataAt") or persisted.get("lastBlockchainDataAt"),
        "ledgerUpdatedAt": sync_result.get("ledgerUpdatedAt") or persisted.get("ledgerUpdatedAt"),
        "lastSyncError": sync_result.get("syncError") or persisted.get("lastSyncError"),
        "imported_count": len(sync_result.get("imported", [])),
    }


def _load(path, default):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, type(default)) else default
    except Exception:
        return default


def _save(path, value):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _persist_events(actions):
    if not actions:
        return
    events = _load(EVENTS_FILE, [])
    events.extend(actions)
    _save(EVENTS_FILE, events[-1000:])


SNAPSHOT_REFRESH_TRIGGER_SECONDS = 5 * 60
SNAPSHOT_REFRESH_RETRY_SECONDS = 2 * 60
SNAPSHOT_FRESHNESS_LIMIT_SECONDS = 20 * 60


def _refresh_timestamp(value):
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return stamp if stamp.tzinfo is not None else None
    except (TypeError, ValueError):
        return None


def _bot_snapshot_sync_usable(wallet_sync):
    """True only when BOT balances are verified, even if FULL WALLET is partial."""
    if not isinstance(wallet_sync, dict):
        return False
    status = str(wallet_sync.get("syncStatus") or "").upper()
    if status == "FRESH":
        return (wallet_sync.get("ok") is True
                and wallet_sync.get("botWalletBalancesVerified") is True)
    return (
        status == "DEGRADED"
        and wallet_sync.get("syncError") == "FULL_WALLET_BALANCE_VERIFICATION_INCOMPLETE"
        and wallet_sync.get("botWalletBalancesVerified") is True
    )


def _bot_snapshot_reconciled(state, generated):
    """Require a newer BOT-wallet sync and SELL-position reconciliation."""
    status = str(state.get("syncStatus") or "").upper()
    bot_sync = _refresh_timestamp(state.get("lastSuccessfulBotWalletSync"))
    if status == "FRESH":
        full_wallet_sync = _refresh_timestamp(state.get("lastSuccessfulWalletSync"))
        if full_wallet_sync is None or full_wallet_sync < generated:
            return False
    elif not (status == "DEGRADED"
              and state.get("lastSyncError") == "FULL_WALLET_BALANCE_VERIFICATION_INCOMPLETE"):
        return False
    reconciliation = _refresh_timestamp(state.get("lastSuccessfulReconciliation"))
    return bool(bot_sync is not None and bot_sync >= generated
                and reconciliation is not None and reconciliation >= generated)


def _request_snapshot_refresh_if_stale(real_trader, swing_executor):
    """Proactively refresh after 5m; retry every 2m until BOT sync + SELL reconciliation.

    FULL WALLET valuation/balance completeness is an independent dimension. A
    verified BOT wallet may remain DEGRADED solely because unrelated external
    wallet assets are incomplete; that state is sufficient for BOT admission,
    but must never be displayed as a complete FULL WALLET reconciliation.
    Dispatch is never treated as success. Success requires a newer snapshot,
    verified BOT-wallet sync, and successful per-position SELL reconciliation.
    """
    try:
        state = real_trader.load_state()
        if not isinstance(state, dict):
            return "STATE_UNAVAILABLE"
        now = datetime.now(timezone.utc)
        generated = _refresh_timestamp(state.get("lastBlockchainSnapshotGeneratedAt"))
        snapshot_age = (now - generated).total_seconds() if generated else None

        requested_from = _refresh_timestamp(state.get("accounting_refresh_requested_from_snapshot_at"))
        request_pending = requested_from is not None
        if request_pending:
            loaded_new_snapshot = generated is not None and generated > requested_from
            fully_reconciled = (
                loaded_new_snapshot and _bot_snapshot_reconciled(state, generated)
            )
            if fully_reconciled:
                state.pop("accounting_refresh_requested_from_snapshot_at", None)
                state.pop("accounting_refresh_requested_at", None)
                state.pop("accounting_refresh_last_error", None)
                state["accounting_refresh_pending"] = False
                real_trader.save_state(state)
                return "REFRESH_CONFIRMED"
            last_attempt = _refresh_timestamp(state.get("accounting_refresh_last_attempt_at"))
            if last_attempt is not None and 0 <= (now - last_attempt).total_seconds() < SNAPSHOT_REFRESH_RETRY_SECONDS:
                return "RETRY_WAIT"

        elif snapshot_age is not None and 0 <= snapshot_age < SNAPSHOT_REFRESH_TRIGGER_SECONDS:
            if _bot_snapshot_reconciled(state, generated):
                return ("FRESH" if str(state.get("syncStatus") or "").upper() == "FRESH"
                        else "BOT_SYNC_FRESH_FULL_WALLET_PARTIAL")

        # Missing/invalid/future timestamps fail closed and trigger collection.
        # Record the baseline before dispatch so a 204 response cannot be
        # mistaken for a refreshed snapshot. Every retry retains that baseline.
        if not request_pending:
            state["accounting_refresh_requested_from_snapshot_at"] = (
                generated.isoformat() if generated else now.isoformat()
            )
            state["accounting_refresh_requested_at"] = now.isoformat()
        state["accounting_refresh_pending"] = True
        result = swing_executor._request_accounting_refresh(state)
        return result if result in {"DISPATCHED", "THROTTLED"} else "RETRY_" + str(result)
    except Exception as exc:  # noqa: BLE001 - watchdog must not interrupt SELL management
        print(f"::warning::REAL accounting refresh watchdog failed: {type(exc).__name__}: {str(exc)[:180]}",
              file=sys.stderr, flush=True)
        return "FAILED"


def _reconcile_real_wallets(real_trader, swing_executor):
    actions = []
    try:
        positions = real_trader.load_state().get("positions", {})
    except Exception as exc:
        return [{"action": "MANUAL_SELL_RECONCILIATION", "status": "ERROR",
                 "error": f"{type(exc).__name__}: {str(exc)[:400]}", "at": _now()}]
    for token, position in list(positions.items()):
        if not isinstance(position, dict):
            continue
        symbol = str(position.get("symbol") or token[:8])
        try:
            result = swing_executor.reconcile_position_wallet(token)
            status = result.get("status")
            if status == "CLOSED_MANUAL_RECONCILED":
                actions.append({"action": "MANUAL_SELL_RECONCILIATION", "token": token,
                                "symbol": symbol, "status": "CLOSED", "at": _now()})
            elif status == "MANUAL_RECONCILED":
                actions.append({"action": "MANUAL_SELL_RECONCILIATION", "token": token,
                                "symbol": symbol, "status": "PARTIAL", "at": _now()})
            elif status == "DUST_RECONCILED":
                if result.get("manual_disposal"):
                    actions.append({"action": "MANUAL_SELL_RECONCILIATION", "token": token,
                                    "symbol": symbol, "status": "CLOSED", "at": _now()})
                actions.append({"action": "DUST_RECONCILIATION", "token": token,
                                "symbol": symbol, "status": "DUST_CLOSED",
                                "wallet_quantity_raw": result.get("wallet_quantity"),
                                "reason": "NEGLIGIBLE_RESIDUAL_AFTER_DISPOSAL", "at": _now()})
        except Exception as exc:
            actions.append({"action": "MANUAL_SELL_RECONCILIATION", "token": token,
                            "symbol": symbol, "status": "ERROR",
                            "error": f"{type(exc).__name__}: {str(exc)[:400]}", "at": _now()})
    return actions



def reconcile():
    # Do not even import the executor while disabled.
    enabled = os.getenv("REAL_TRADING_ENABLED", "false").strip().lower() == "true"
    dry_run = os.getenv("REAL_TRADING_DRY_RUN", "true").strip().lower() == "true"
    if not enabled:
        return {"status": "disabled", "actions": []}
    if dry_run:
        # The bridge must not reconcile or initialize state in dry-run mode.
        # Use real_trader's explicit prepare_* routines separately for quote
        # validation; reconciliation is reserved for live-enabled operation.
        return {"status": "dry_run", "actions": []}

    import real_trading_config as cfg
    import real_trader
    import real_swing_sell_executor as swing_executor

    # Wallet reconciliation is REAL-state work, not PAPER signal processing.
    # The read-only blockchain accounting snapshot is the import authority for
    # newly discovered manual BUY lots. This path never signs or broadcasts.
    migrated = swing_executor.migrate_if_needed()
    refresh_dispatch = _request_snapshot_refresh_if_stale(real_trader, swing_executor)
    if refresh_dispatch not in {"FRESH", "BOT_SYNC_FRESH_FULL_WALLET_PARTIAL", "REFRESH_CONFIRMED", "DISPATCH_RECENT"}:
        print(f"REAL blockchain snapshot refresh: {refresh_dispatch}", flush=True)
    import real_wallet_reconciliation
    try:
        wallet_sync = real_wallet_reconciliation.reconcile_manual_buys(real_trader)
    except Exception as exc:  # noqa: BLE001 - keep independent SELL reconciliation alive
        wallet_sync = {"ok": False, "syncStatus": "FAILED",
                       "syncError": f"wallet reconciliation exception: {type(exc).__name__}: {str(exc)[:240]}",
                       "lastSyncAttemptAt": _now(), "imported": []}
    actions = []
    for imported in wallet_sync.get("imported", []):
        actions.append({"action": "MANUAL_BUY_IMPORT" if imported.get("source") == "MANUAL" else "BUY_RECONCILED",
                        "status": "OPEN", **imported,
                        "sellManagementEnabled": True, "at": _now()})
    if not wallet_sync.get("ok"):
        actions.append({"action": "WALLET_RECONCILIATION", "status": wallet_sync.get("syncStatus", "FAILED"),
                        "error": wallet_sync.get("syncError"), "at": _now()})
    # Do not perform a second full wallet-balance pass here. Each open position
    # is reconciled exactly once in the SELL loop by reconcile_position(), which
    # first resolves any pending SELL intent and then verifies its live balance.
    # This avoids serial duplicate RPC reads while preserving BUY fail-closed:
    # snapshot health and every position-level wallet result are combined below.
    snapshot_sync_ok = _bot_snapshot_sync_usable(wallet_sync)
    wallet_position_errors = []
    if migrated and real_trader.load_state().get("positions"):
        wallet_position_errors.append({
            "status": "MIGRATION_BASELINE",
            "error": "SELL position verification deferred during one-time strategy migration",
        })
    pre_paper_action_count = len(actions)
    _persist_events(actions)

    # REAL BUY discovery is handled by tools.real_buy_pipeline. This bridge
    # owns only REAL wallet reconciliation and SELL V2; it must not inspect
    # PAPER positions, signals, capacity, cooldowns or risk state.
    if STATE_FILE.exists():
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise RuntimeError("Invalid REAL bridge state; refusing to overwrite it")
    else:
        state = {}
    pre_paper_action_count = len(actions)
    legacy_bridge = state.setdefault("legacy_pending_sell", [])
    for token in list(state.get("pending_sell", [])):
        legacy_bridge.append({"token": token, "archived_at": _now(),
                              "reason": "legacy bridge sell is never replayed"})
    state["pending_sell"] = []

    # Recover only persisted REAL Swing V2 intents. This is SELL/ledger
    # recovery and is deliberately independent of PAPER state.
    try:
        for recovered in swing_executor.startup_recovery():
            label = "ACCOUNTING_REPAIR" if recovered.get("action") == "ACCOUNTING_REPAIR" else "SELL_RECOVERY"
            actions.append({**recovered, "action": label,
                            "result_action": recovered.get("action"), "at": _now()})
    except Exception as exc:  # noqa: BLE001 - keep SELL recovery visible and fail-safe
        actions.append({"action": "SELL_RECOVERY", "status": "ERROR",
                        "error": str(exc)[:500], "at": _now()})

    # Keep a known ledger snapshot available even if a later market input
    # read fails; the exception path must still mark every known position UNVERIFIED.
    real_state = real_trader.load_state()

    # REAL positions now exit only through fresh market-price observations and
    # the authoritative Swing SELL V2 policy. A PAPER close is NOT a SELL signal.
    if not migrated:
        try:
            # Production SELL decisions use the same standalone market-price
            # resolver as the read-only REAL portfolio and SELL V2 preview.
            # Telegram/menu modules are deliberately absent from this path.
            import real_market_price as market_prices
            market_snapshot = market_prices.load_market_snapshot()
            token_metadata = market_prices.load_token_metadata()
            real_state = real_trader.load_state()

            def reference_quote(token):
                item = token_metadata.get(str(token).lower())
                if not isinstance(item, dict):
                    return None
                try:
                    decimals = int(item["decimals"])
                    if not 0 <= decimals <= 36:
                        return None
                    wallet = real_trader.wallet_address()
                    amount_in = 10 ** 18
                    fee, amount_out_raw, _calldata, _deadline = real_trader.quote_best_live_fee(
                        cfg.WSDA_ADDRESS, token, token, wallet, amount_in,
                        value_wei=amount_in,
                    )
                    amount_out_raw = int(amount_out_raw)
                    if amount_out_raw <= 0:
                        return None
                    # Read-only 1 SDA BUY-side mark, never an executable SELL quote.
                    price = (10 ** decimals) / amount_out_raw
                    return {
                        "price_sda": price,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "source": "PinetSwap 1 SDA BUY-side reference quote",
                        "quote_amount_sda": 1,
                        "quote_side": "BUY_REFERENCE",
                        "fee_tier": int(fee),
                    }
                except Exception:
                    return None

            previous_evidence = state.get("sell_position_evidence")
            if not isinstance(previous_evidence, dict):
                previous_evidence = {}
            current_evidence = {}

            def record_position_evidence(token, status, wallet_status, price_age=None,
                                         error=None, timestamp=None):
                stamp = timestamp or _now()
                failure = _sell_failure_category(status, error)
                if not _wallet_balance_verified(wallet_status) and status != "NO_POSITION":
                    failure = failure or "WALLET_BALANCE_UNVERIFIED"
                previous = previous_evidence.get(token)
                previous = previous if isinstance(previous, dict) else {}
                # The decision evaluation can be valid even when the existing
                # signer fails before broadcast; preserve its timestamp separately.
                successful = failure is None or failure == "SELL_EXECUTION_PREPARATION_FAILED"
                last_success = stamp if successful else previous.get("last_successful_evaluation")
                record = {
                    "token": token,
                    "failure_category": failure,
                    "timestamp": stamp,
                    "last_successful_evaluation": last_success,
                    "price_age_seconds": price_age,
                    "wallet_verification_status": wallet_status or "UNKNOWN",
                    "status": status or "UNVERIFIED",
                }
                current_evidence[token] = record
                return record

            for token, real_pos in list(real_state.get("positions", {}).items()):
                if not isinstance(real_pos, dict):
                    continue
                symbol = str(real_pos.get("symbol") or token[:8])
                wallet_verification_status = "UNKNOWN"
                try:
                    # A known automatic SELL is finalized before the wallet may be compared.
                    reconciliation = swing_executor.reconcile_position(token)
                    intent_result = reconciliation.get("intent")
                    if intent_result:
                        actions.append({**intent_result, "action": "SELL_RECOVERY",
                                        "result_action": intent_result.get("action"),
                                        "token": token, "symbol": symbol, "at": _now()})
                    wallet_reconciliation = reconciliation.get("wallet") or {}
                    wallet_verification_status = wallet_reconciliation.get("status") or "UNKNOWN"
                    if (not _wallet_balance_verified(wallet_verification_status)
                            and wallet_verification_status not in {"SELL_INTENT_ACTIVE", "NO_POSITION"}):
                        wallet_position_errors.append({
                            "token": token, "status": wallet_verification_status,
                            "error": wallet_reconciliation.get("error") or "position wallet balance was not verified",
                        })
                    if wallet_verification_status == "CLOSED_MANUAL_RECONCILED":
                        at = _now()
                        evidence = record_position_evidence(token, "CLOSED", wallet_verification_status, timestamp=at)
                        actions.append({"action": "MANUAL_SELL_RECONCILIATION",
                                        "token": token, "symbol": symbol, "status": "CLOSED",
                                        **evidence, "at": at})
                        continue
                    if wallet_verification_status == "MANUAL_RECONCILED":
                        actions.append({"action": "MANUAL_SELL_RECONCILIATION", "token": token,
                                        "symbol": symbol, "status": "PARTIAL", "at": _now()})
                    if wallet_verification_status == "DUST_RECONCILED":
                        if wallet_reconciliation.get("manual_disposal"):
                            actions.append({"action": "MANUAL_SELL_RECONCILIATION",
                                            "token": token, "symbol": symbol,
                                            "status": "CLOSED", "at": _now()})
                        at = _now()
                        evidence = record_position_evidence(token, "DUST_CLOSED", wallet_verification_status, timestamp=at)
                        actions.append({"action": "DUST_RECONCILIATION", "token": token,
                                        "symbol": symbol, "status": "DUST_CLOSED",
                                        "wallet_quantity_raw": wallet_reconciliation.get("wallet_quantity"),
                                        "reason": "NEGLIGIBLE_RESIDUAL_AFTER_DISPOSAL",
                                        **evidence, "at": at})
                        continue
                    if wallet_verification_status == "SELL_INTENT_ACTIVE":
                        at = _now()
                        evidence = record_position_evidence(token, "SELL_INTENT_PENDING",
                                                            wallet_verification_status, timestamp=at)
                        actions.append({"action": "SELL_DECISION", "token": token,
                                        "symbol": symbol, "status": "SELL_INTENT_PENDING",
                                        "stage": wallet_reconciliation.get("stage"),
                                        **evidence, "at": at})
                        continue
                    if wallet_verification_status == "NO_POSITION":
                        continue
                    market = market_prices.resolve_market_price(
                        token, market_snapshot,
                        now=datetime.now(timezone.utc),
                        supabase_lookup=market_prices.newest_supabase_price,
                        reference_quote_lookup=reference_quote,
                    )
                    if market is None:
                        at = _now()
                        evidence = record_position_evidence(token, "PRICE_UNAVAILABLE",
                                                            wallet_verification_status, timestamp=at)
                        actions.append({"action": "SELL_DECISION", "token": token,
                                        "symbol": symbol, "status": "PRICE_UNAVAILABLE",
                                        **evidence, "at": at})
                        continue
                    result = swing_executor.evaluate_position(
                        token, symbol, market["price_sda"], market.get("timestamp"),
                        wallet_reconciled=True
                    )
                    at = _now()
                    evidence = record_position_evidence(
                        token, result.get("status"), wallet_verification_status,
                        price_age=market.get("age_seconds"), error=result.get("error"), timestamp=at,
                    )
                    actions.append({"action": "SELL_DECISION", "token": token,
                                    "symbol": symbol,
                                    "decision_price": market["price_sda"],
                                    "price_timestamp": market.get("timestamp"),
                                    "price_age_seconds": market.get("age_seconds"),
                                    "price_source": market.get("source"),
                                    **{key: value for key, value in result.items() if key != "action"},
                                    **evidence,
                                    "decision_action": result.get("action"),
                                    "at": at})
                except Exception as exc:
                    at = _now()
                    if (not _wallet_balance_verified(wallet_verification_status)
                            and wallet_verification_status not in {"SELL_INTENT_ACTIVE", "NO_POSITION"}):
                        wallet_position_errors.append({
                            "token": token, "status": wallet_verification_status,
                            "error": f"{type(exc).__name__}: {str(exc)[:300]}",
                        })
                    evidence = record_position_evidence(
                        token, "ERROR", wallet_verification_status,
                        error=f"{type(exc).__name__}: {str(exc)[:500]}", timestamp=at,
                    )
                    actions.append({"action": "SELL_DECISION", "token": token,
                                    "symbol": symbol, "status": "ERROR",
                                    "error": f"{type(exc).__name__}: {str(exc)[:500]}",
                                    **evidence, "at": at})
            state["sell_position_evidence"] = current_evidence
        except Exception as exc:
            error = f"{type(exc).__name__}: {str(exc)[:500]}"
            wallet_position_errors.append({
                "status": "GLOBAL_SELL_STAGE_FAILURE", "error": error,
            })
            at = _now()
            actions.append({"action": "SELL_DECISION", "status": "ERROR",
                            "failure_category": "GLOBAL_SELL_STAGE_FAILURE",
                            "error": error, "at": at})
            previous_evidence = state.get("sell_position_evidence")
            previous_evidence = previous_evidence if isinstance(previous_evidence, dict) else {}
            state["sell_position_evidence"] = {
                token: {
                    "token": token, "failure_category": "GLOBAL_SELL_STAGE_FAILURE",
                    "timestamp": at,
                    "last_successful_evaluation": (previous_evidence.get(token) or {}).get("last_successful_evaluation"),
                    "price_age_seconds": None, "wallet_verification_status": "UNKNOWN",
                    "status": "ERROR",
                }
                for token in real_state.get("positions", {})
            }

    # Publish wallet reconciliation health only after every open position
    # has had its single, ordered wallet check inside the SELL-first loop.
    try:
        real_state = real_trader.load_state()
        if snapshot_sync_ok and not wallet_position_errors:
            # Keep FULL WALLET incompleteness visible while confirming BOT sync.
            # The BOT BUY gate accepts only this exact, independently verified
            # degraded state; it does not accept generic reconciliation errors.
            full_wallet_partial = (
                str(wallet_sync.get("syncStatus") or "").upper() == "DEGRADED"
                and wallet_sync.get("syncError") == "FULL_WALLET_BALANCE_VERIFICATION_INCOMPLETE"
            )
            real_state["lastSuccessfulReconciliation"] = _now()
            if full_wallet_partial:
                wallet_sync["ok"] = False
                wallet_sync["syncStatus"] = "DEGRADED"
                wallet_sync["syncError"] = "FULL_WALLET_BALANCE_VERIFICATION_INCOMPLETE"
                real_state["syncStatus"] = "DEGRADED"
                real_state["lastSyncError"] = "FULL_WALLET_BALANCE_VERIFICATION_INCOMPLETE"
            else:
                wallet_sync["ok"] = True
                wallet_sync["syncStatus"] = "FRESH"
                wallet_sync["syncError"] = None
                real_state["syncStatus"] = "FRESH"
                real_state["lastSyncError"] = None
            wallet_sync["lastSuccessfulReconciliation"] = real_state["lastSuccessfulReconciliation"]
        elif snapshot_sync_ok:
            wallet_sync["ok"] = False
            wallet_sync["syncStatus"] = "DEGRADED"
            wallet_sync["syncError"] = "; ".join(
                f"{item.get('token') or 'REAL wallet'}: {item.get('error') or item.get('status')}"
                for item in wallet_position_errors
            ) or "position wallet verification incomplete"
            real_state["syncStatus"] = "DEGRADED"
            real_state["lastSyncAttemptAt"] = wallet_sync.get("lastSyncAttemptAt") or _now()
            real_state["lastSyncError"] = wallet_sync["syncError"]
            actions.append({"action": "WALLET_RECONCILIATION", "status": "DEGRADED",
                            "error": wallet_sync["syncError"], "at": _now()})
        else:
            wallet_sync["ok"] = False
            real_state["syncStatus"] = wallet_sync.get("syncStatus") or "FAILED"
            real_state["lastSyncAttemptAt"] = wallet_sync.get("lastSyncAttemptAt") or real_state.get("lastSyncAttemptAt")
            real_state["lastSyncError"] = wallet_sync.get("syncError") or "blockchain snapshot reconciliation failed"
        save_ok = _safe_save_real_state(real_trader, real_state, wallet_sync, actions)
        if not save_ok:
            actions.append({"action": "SELL_DECISION", "status": "ERROR",
                            "failure_category": "REAL_LEDGER_WRITE_FAILED",
                            "error": wallet_sync.get("syncError") or "REAL ledger write failed",
                            "at": _now()})
    except Exception as exc:
        wallet_sync["ok"] = False
        wallet_sync["syncStatus"] = "DEGRADED"
        wallet_sync["syncError"] = f"REAL ledger health update failed: {type(exc).__name__}: {str(exc)[:240]}"
        actions.append({"action": "WALLET_RECONCILIATION", "status": "FAILED",
                        "error": wallet_sync["syncError"], "at": _now()})
        actions.append({"action": "SELL_DECISION", "status": "ERROR",
                        "failure_category": "GLOBAL_SELL_STAGE_FAILURE",
                        "error": wallet_sync["syncError"], "at": _now()})

    state["pending_sell"] = []
    state["last_run"] = _now()
    state["last_actions"] = actions
    health = sell_health(actions, real_state.get("positions", {}))
    state["last_real_reconciliation_at"] = state["last_run"]
    state["last_real_sell_evaluation_at"] = health["at"]
    state["wallet_sync"] = _wallet_sync_summary(wallet_sync, real_trader)
    state["real_positions_evaluated"] = health["evaluated"]
    if migrated:
        health["note"] = "MIGRATION_BASELINE"
    state["sell_health"] = health
    _save(STATE_FILE, state)
    _persist_events(actions[pre_paper_action_count:])
    if health["protection_status"] == "DEGRADED":
        print(f"::warning::REAL SELL HEALTH DEGRADED {json.dumps(health['errors'], default=str)[:1500]}",
              file=sys.stderr, flush=True)
    elif health["protection_status"] == "UNVERIFIED":
        print(f"::warning::REAL SELL HEALTH UNVERIFIED {json.dumps(health['unverified'], default=str)[:1500]}",
              file=sys.stderr, flush=True)
    status = "reconciled" if health["protection_status"] == "ACTIVE" else "reconciled_sell_" + health["protection_status"].lower()
    return {"status": status, "sell_health": health["health"],
            "sell_health_detail": health, "paper_state": "NOT_USED",
            "actions": actions, "sell_strategy": "swing_v2"}
