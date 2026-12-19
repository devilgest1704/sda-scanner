#!/usr/bin/env python3
"""Publish sync health without replacing verified accounting on failure."""
import json
import os
import sys
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from real_accounting_health import snapshot_digest, timestamp

SNAPSHOT = Path("real_accounting_state.json")
HEALTH = Path("real_accounting_sync_health.json")
EVIDENCE = Path("accounting_evidence")


def _read(path):
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def _write(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _valid_bot_portfolio_lower_bound(snapshot):
    if snapshot.get("bot_portfolio_value_lower_bound") is not True:
        return False
    try:
        value = Decimal(str(snapshot.get("bot_portfolio_value_sda")))
    except (InvalidOperation, TypeError, ValueError):
        return False
    return value.is_finite() and value > 0


def eligible(snapshot, report, now):
    if not isinstance(snapshot, dict) or not isinstance(report, dict):
        return False
    validation = snapshot.get("validation")
    generated = timestamp(snapshot.get("generated_at"))
    partial_bot_value_valid = _valid_bot_portfolio_lower_bound(snapshot)
    open_positions_valued = isinstance(validation, dict) and validation.get("open_positions_valued") is True
    return bool(
        snapshot.get("schema_version") == 1
        and snapshot.get("chain_id") == 97453
        and snapshot.get("wallet")
        and generated is not None and generated <= now
        and snapshot.get("pagination_exhausted") is True
        and snapshot.get("bot_reconciliation_status") == "COMPLETE"
        and not snapshot.get("bot_unresolved_transactions")
        and report.get("bot_reconciliation_status", snapshot.get("bot_reconciliation_status")) == "COMPLETE"
        and report.get("reconciliation_status") in {"COMPLETE", "INCOMPLETE"}
        and isinstance(validation, dict)
        and validation.get("all_pagination_exhausted") is True
        and validation.get("router_evidence_verified") is True
        and not validation.get("detail_fetch_errors")
        and not validation.get("log_fetch_errors")
        and validation.get("cash_reconciliation_zero") is True
        and validation.get("ledger_loaded") is True
        and validation.get("native_balance_verified") is True
        # A BOT accounting snapshot may be reconciled even when one or more
        # current token SELL quotes are unavailable. In that case publish only
        # the evidence-backed lower bound; Telegram labels valuation partial.
        and (open_positions_valued or partial_bot_value_valid)
        and isinstance(snapshot.get("open_positions"), list)
        and isinstance(snapshot.get("buy_transactions"), list)
    )


def _existing_verified_state(now):
    """Retain metadata only for the last snapshot previously published as verified."""
    try:
        snapshot = _read(SNAPSHOT)
    except (OSError, ValueError):
        snapshot = None
    try:
        previous = _read(HEALTH)
    except (OSError, ValueError):
        previous = {}
    if not isinstance(previous, dict):
        previous = {}
    digest = snapshot_digest(snapshot) if isinstance(snapshot, dict) else None
    previously_verified = bool(
        isinstance(snapshot, dict)
        and snapshot.get("bot_reconciliation_status") == "COMPLETE"
        and isinstance(snapshot.get("validation"), dict)
        and snapshot["validation"].get("router_evidence_verified") is True
        and snapshot["validation"].get("cash_reconciliation_zero") is True
        and timestamp(snapshot.get("generated_at")) is not None
        and (
            previous.get("snapshot_sha256") == digest
            or previous.get("last_verified_generated_at") == snapshot.get("generated_at")
        )
    )
    if not previously_verified:
        return previous, None
    block = (snapshot.get("blockchain_range") or {}).get("latest_block")
    return previous, {
        "last_verified_generated_at": snapshot.get("generated_at"),
        "last_verified_block": block,
        "snapshot_sha256": digest,
        "snapshot_generated_at": snapshot.get("generated_at"),
    }


def _snapshot_block(snapshot):
    value = (snapshot.get("blockchain_range") or {}).get("latest_block")
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value, 0) if isinstance(value, str) else int(value)
    except (TypeError, ValueError):
        return None


def _candidate_is_newer(candidate, verified):
    """Reject a complete-looking candidate that would move verified accounting backwards."""
    if not verified:
        return True, None
    digest = snapshot_digest(candidate)
    if digest == verified.get("snapshot_sha256"):
        # Exact same verified identity is idempotent; keep the existing bytes.
        return True, None
    candidate_at = timestamp(candidate.get("generated_at"))
    previous_at = timestamp(verified.get("last_verified_generated_at"))
    if candidate_at is None or previous_at is None:
        return False, "candidate or previous verified snapshot timestamp is unavailable"
    if candidate_at <= previous_at:
        return False, "candidate snapshot timestamp is not newer than the last verified snapshot"
    candidate_block = _snapshot_block(candidate)
    previous_block = _snapshot_block({"blockchain_range": {"latest_block": verified.get("last_verified_block")}})
    if candidate_block is None:
        return False, "candidate snapshot has no valid latest block identity"
    if verified.get("last_verified_block") is not None and previous_block is None:
        return False, "previous verified snapshot block identity is invalid"
    if previous_block is not None and candidate_block < previous_block:
        return False, "candidate snapshot block is older than the last verified snapshot"
    return True, None


def _collector_failure():
    """Extract a bounded, credential-safe failure summary from the collector log."""
    try:
        lines = (EVIDENCE / "collector.log").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "REBUILD_INCOMPLETE", "collector log unavailable"
    joined = "\\n".join(lines[-80:])
    categories = (
        "LOG_FETCH_NULL", "LOG_FETCH_FAILED", "LOG_FETCH_INCOMPLETE",
        "RECEIPT_MISMATCH", "BLOCK_HASH_MISMATCH", "REORG_DETECTED",
    )
    for category in categories:
        if category in joined:
            break
    else:
        if "429 Client Error" in joined or "HTTP 429" in joined:
            category = "EXPLORER_HTTP_429"
        elif "521 Server Error" in joined or "HTTP 521" in joined:
            category = "EXPLORER_HTTP_521"
        elif "ReadTimeout" in joined or "Timeout" in joined:
            category = "UPSTREAM_TIMEOUT"
        else:
            category = "REBUILD_INCOMPLETE"
    error_line = next(
        (line.strip() for line in reversed(lines[-80:])
         if "Error:" in line or "Exception:" in line),
        category,
    )
    if "HTTPError" in error_line:
        error_type = "HTTPError"
    elif "ReadTimeout" in error_line or "Timeout" in error_line:
        error_type = "Timeout"
    elif "ConnectionError" in error_line:
        error_type = "ConnectionError"
    else:
        error_type = "collector failure"
    # Never copy raw request URLs or response bodies into persistent diagnostics.
    return category, f"{category}: {error_type}"


def _safe_error_map(values):
    if not isinstance(values, dict):
        return {}
    safe = {}
    for tx, error in values.items():
        message = str(error).lower()
        if "429" in message:
            code = "HTTP_429"
        elif "521" in message:
            code = "HTTP_521"
        elif "timeout" in message:
            code = "TIMEOUT"
        elif "log_fetch_null" in message:
            code = "LOG_FETCH_NULL"
        elif "log_fetch_incomplete" in message:
            code = "LOG_FETCH_INCOMPLETE"
        elif "receipt_mismatch" in message:
            code = "RECEIPT_MISMATCH"
        elif "block_hash_mismatch" in message:
            code = "BLOCK_HASH_MISMATCH"
        elif "reorg_detected" in message:
            code = "REORG_DETECTED"
        else:
            code = "FETCH_FAILED"
        safe[str(tx)] = code
    return safe


def _collector_retry_count():
    try:
        lines = (EVIDENCE / "collector.log").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    return sum(1 for line in lines if "ACCOUNTING_RETRY" in line)


def _write_failure_diagnostics(now, category, snapshot=None, report=None, reason=None):
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    report = report if isinstance(report, dict) else {}
    validation = snapshot.get("validation") if isinstance(snapshot.get("validation"), dict) else {}
    unresolved = list(snapshot.get("bot_unresolved_transactions") or [])
    unresolved.extend(report.get("unresolved_hashes_or_items") or [])
    discrepancies = report.get("ledger_discrepancies") or {}
    for key, values in discrepancies.items():
        if isinstance(values, list):
            for value in values:
                if isinstance(value, str) and value.startswith("0x"):
                    unresolved.append(value)
                elif isinstance(value, dict):
                    for field in ("tx", "hash", "sell_tx", "buy_tx", "matched_sell_tx"):
                        candidate = value.get(field)
                        if isinstance(candidate, str) and candidate.startswith("0x"):
                            unresolved.append(candidate)
                        elif isinstance(candidate, list):
                            unresolved.extend(x for x in candidate if isinstance(x, str) and x.startswith("0x"))
    for key in ("detail_fetch_errors", "log_fetch_errors"):
        errors = validation.get(key) or report.get(key)
        if isinstance(errors, dict):
            unresolved.extend(str(tx) for tx in errors)
    for row in report.get("unmatched_sells") or []:
        if isinstance(row, dict) and row.get("sell_tx"):
            unresolved.append(str(row["sell_tx"]))
    for row in report.get("unmatched_transfer_outs") or []:
        if isinstance(row, dict) and row.get("tx"):
            unresolved.append(str(row["tx"]))
    unresolved = sorted(set(str(tx) for tx in unresolved))
    external_flows = report.get("external_flows") if isinstance(report.get("external_flows"), dict) else {}
    diagnostic = {
        "schema_version": 1,
        "attempt_at": now.isoformat(),
        "workflow_run_id": os.environ.get("GITHUB_RUN_ID"),
        "code_sha": os.environ.get("GITHUB_SHA"),
        "failure_category": category,
        "failure_reason": str(reason or category)[:2000],
        "collector_error": str(reason or category)[:1000],
        "affected_transaction_hashes": unresolved,
        "missing_evidence": {
            "detail_fetch_errors": _safe_error_map(validation.get("detail_fetch_errors") or report.get("detail_fetch_errors") or {}),
            "log_fetch_errors": _safe_error_map(validation.get("log_fetch_errors") or report.get("log_fetch_errors") or {}),
            "router_evidence_verified": validation.get("router_evidence_verified"),
            "all_pagination_exhausted": validation.get("all_pagination_exhausted"),
            "ledger_discrepancies": discrepancies,
            "unmatched_sells": report.get("unmatched_sells") or [],
            "unmatched_transfer_outs": report.get("unmatched_transfer_outs") or [],
            "unpriced_assets": report.get("unpriced_assets") or [],
            "wallet_value_complete": report.get("current_wallet_value_complete"),
        },
        "retry_attempts": (
            report.get("retry_attempts", validation.get("retry_attempts"))
            if report.get("retry_attempts", validation.get("retry_attempts")) is not None
            else _collector_retry_count()
        ),
        "cash_reconciliation_delta": external_flows.get(
            "cash_reconciliation_delta_sda",
            report.get(
                "cash_reconciliation_delta_sda",
                report.get("cash_reconciliation_delta", snapshot.get("cash_reconciliation_delta_sda")),
            ),
        ),
        "bot_reconciliation_status": report.get(
            "bot_reconciliation_status", snapshot.get("bot_reconciliation_status")
        ),
        "full_wallet_reconciliation_status": report.get("reconciliation_status"),
        "unresolved_transactions": unresolved,
    }
    _write(EVIDENCE / "failed_rebuild_diagnostics.json", diagnostic)
    return diagnostic


def publish(outcome, now=None):
    now = now or datetime.now(UTC)
    previous, verified = _existing_verified_state(now)
    health = dict(previous)
    health.update(
        schema_version=1,
        status="DEGRADED",
        updated_at=now.isoformat(),
        latest_rebuild_attempt_at=now.isoformat(),
        latest_rebuild_status="IN_PROGRESS" if outcome == "start" else "INCOMPLETE",
        latest_rebuild_failure_reason=None if outcome == "start" else "REBUILD_INCOMPLETE",
        latest_rebuild_unresolved_transactions=[],
        reason="rebuild in progress" if outcome == "start" else "rebuild incomplete or failed",
    )
    if verified:
        health.update(verified)
    else:
        health.setdefault("snapshot_sha256", None)
        health.setdefault("snapshot_generated_at", None)

    complete = False
    candidate = {}
    report = {}
    if outcome == "failure":
        category, collector_error = _collector_failure()
        health["latest_rebuild_failure_reason"] = category
        health["reason"] = collector_error
    if outcome == "success":
        try:
            candidate = _read(EVIDENCE / "candidate_accounting_state.json")
            report = _read(EVIDENCE / "real_accounting_report.json")
        except (OSError, ValueError) as exc:
            health["reason"] = f"rebuild diagnostics unavailable: {type(exc).__name__}: {exc}"
            health["latest_rebuild_failure_reason"] = "REBUILD_DIAGNOSTICS_UNAVAILABLE"
        else:
            health["bot_reconciliation_status"] = candidate.get("bot_reconciliation_status")
            health["full_wallet_reconciliation_status"] = report.get("reconciliation_status")
            health["wallet_value_complete"] = report.get(
                "current_wallet_value_complete", candidate.get("wallet_value_complete")
            )
            health["bot_portfolio_value_sda"] = candidate.get("bot_portfolio_value_sda")
            health["bot_portfolio_value_complete"] = candidate.get("bot_portfolio_value_complete") is True
            health["bot_portfolio_value_lower_bound"] = candidate.get("bot_portfolio_value_lower_bound") is True
            health["wallet_value_method"] = candidate.get("wallet_value_method")
            health["wallet_value_lower_bound"] = candidate.get("wallet_value_lower_bound") is True
            health["bot_portfolio_value_lower_bound"] = candidate.get("bot_portfolio_value_lower_bound") is True
            health["wallet_executable_sell_value_partial_sda"] = candidate.get("wallet_executable_sell_value_partial_sda")
            health["wallet_executable_sell_value_complete"] = candidate.get("wallet_executable_sell_value_complete") is True
            health["bot_executable_sell_value_sda"] = candidate.get("bot_executable_sell_value_sda")
            health["bot_executable_sell_value_complete"] = candidate.get("bot_executable_sell_value_complete") is True
            health["unpriced_assets"] = [
                str(item.get("token") or item.get("symbol") or "UNKNOWN")
                for item in (candidate.get("wallet_valuation") or {}).get("unpriced_assets", [])
                if isinstance(item, dict)
            ]
            if eligible(candidate, report, now):
                monotonic, monotonic_reason = _candidate_is_newer(candidate, verified)
                if not monotonic:
                    health["reason"] = monotonic_reason
                    health["latest_rebuild_failure_reason"] = "SNAPSHOT_NOT_NEWER"
                else:
                    digest = snapshot_digest(candidate)
                    if not verified or digest != verified.get("snapshot_sha256"):
                        _write(SNAPSHOT, candidate)
                    health.update(
                        status="COMPLETE",
                        snapshot_sha256=digest,
                        snapshot_generated_at=candidate["generated_at"],
                        last_verified_generated_at=candidate["generated_at"],
                        last_verified_block=(candidate.get("blockchain_range") or {}).get("latest_block"),
                        latest_rebuild_status="COMPLETE",
                        latest_rebuild_failure_reason=None,
                        latest_rebuild_unresolved_transactions=[],
                        reason=None,
                    )
                    complete = True
            else:
                health["reason"] = "candidate accounting snapshot failed completeness validation"
                if candidate.get("bot_reconciliation_status") != "COMPLETE":
                    health["latest_rebuild_failure_reason"] = "BOT_RECONCILIATION_INCOMPLETE"
                elif report.get("reconciliation_status") not in {"COMPLETE", "INCOMPLETE"}:
                    health["latest_rebuild_failure_reason"] = "FULL_WALLET_STATUS_MISSING"
                else:
                    health["latest_rebuild_failure_reason"] = "CANDIDATE_VALIDATION_FAILED"

    if complete:
        _write(HEALTH, health)
        return True

    if outcome != "start":
        diagnostic = _write_failure_diagnostics(
            now,
            health.get("latest_rebuild_failure_reason") or "REBUILD_INCOMPLETE",
            candidate,
            report,
            health.get("reason"),
        )
        health["latest_rebuild_unresolved_transactions"] = diagnostic["unresolved_transactions"]
    _write(HEALTH, health)
    return False

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in {"start", "success", "failure"}:
        raise SystemExit("usage: publish_real_accounting.py start|success|failure")
    complete = publish(sys.argv[1])
    print("accounting publication:", "COMPLETE" if complete else "DEGRADED")
