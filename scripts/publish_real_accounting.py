#!/usr/bin/env python3
"""Publish sync health without replacing verified accounting on failure."""
import json
import os
import sys
from datetime import UTC, datetime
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


def eligible(snapshot, report, now):
    if not isinstance(snapshot, dict) or not isinstance(report, dict):
        return False
    validation = snapshot.get("validation")
    generated = timestamp(snapshot.get("generated_at"))
    return bool(
        snapshot.get("schema_version") == 1
        and snapshot.get("chain_id") == 97453
        and snapshot.get("wallet")
        and generated is not None and generated <= now
        and snapshot.get("pagination_exhausted") is True
        and snapshot.get("bot_reconciliation_status") == "COMPLETE"
        and not snapshot.get("bot_unresolved_transactions")
        and report.get("reconciliation_status") == "COMPLETE"
        and isinstance(validation, dict)
        and validation.get("all_pagination_exhausted") is True
        and validation.get("router_evidence_verified") is True
        and not validation.get("detail_fetch_errors")
        and not validation.get("log_fetch_errors")
        and validation.get("cash_reconciliation_zero") is True
        and validation.get("ledger_loaded") is True
        and validation.get("open_positions_valued") is True
        and isinstance(snapshot.get("open_positions"), list)
        and isinstance(snapshot.get("buy_transactions"), list)
    )


def publish(outcome, now=None):
    now = now or datetime.now(UTC)
    health = {"schema_version": 1, "status": "DEGRADED", "updated_at": now.isoformat(),
              "snapshot_sha256": None, "snapshot_generated_at": None,
              "reason": "rebuild in progress" if outcome == "start" else "rebuild incomplete or failed"}
    complete = False
    if outcome == "success":
        try:
            snapshot = _read(EVIDENCE / "candidate_accounting_state.json")
            report = _read(EVIDENCE / "real_accounting_report.json")
        except (OSError, ValueError) as exc:
            health["reason"] = f"rebuild diagnostics unavailable: {type(exc).__name__}: {exc}"
        else:
            if eligible(snapshot, report, now):
                _write(SNAPSHOT, snapshot)
                health.update(status="COMPLETE", snapshot_sha256=snapshot_digest(snapshot),
                              snapshot_generated_at=snapshot["generated_at"], reason=None)
                complete = True
    _write(HEALTH, health)
    return complete


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in {"start", "success", "failure"}:
        raise SystemExit("usage: publish_real_accounting.py start|success|failure")
    complete = publish(sys.argv[1])
    print("accounting publication:", "COMPLETE" if complete else "DEGRADED")
