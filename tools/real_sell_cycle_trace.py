"""Persist compact REAL SELL cycle evidence for production verification.

This module is telemetry-only. It never imports the trading executor, signs, or
broadcasts transactions. The scanner remains the sole state writer.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path


TRACE_FILE = "real_sell_cycle_trace.json"


def _now():
    return datetime.now(timezone.utc).isoformat()


def _read(root: Path, name: str, default):
    try:
        value = json.loads((root / name).read_text(encoding="utf-8"))
        return value if isinstance(value, type(default)) else default
    except (OSError, ValueError, TypeError):
        return default


def _pending_sell_intent_count(ledger: dict) -> int:
    keys = set()

    pending = ledger.get("pending_sells") or {}
    pending_items = pending.items() if isinstance(pending, dict) else enumerate(pending) if isinstance(pending, list) else []
    for map_key, item in pending_items:
        if isinstance(item, dict):
            token = str(item.get("token") or map_key).lower()
            position_id = str(item.get("position_id") or "").lower()
            keys.add(f"{token}:{position_id}" if position_id else token)
        else:
            keys.add(str(map_key).lower())

    terminal = {"FAILED", "CONFIRMED", "RECONCILED", "CANCELLED", "REJECTED",
                "EXPIRED", "SUPERSEDED", "QUARANTINED"}
    intents = ledger.get("sell_intents") or {}
    intent_items = intents.items() if isinstance(intents, dict) else enumerate(intents) if isinstance(intents, list) else []
    for map_key, item in intent_items:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or item.get("stage") or "").upper()
        if status and status not in terminal:
            token = str(item.get("token") or "").lower()
            position_id = str(item.get("position_id") or "").lower()
            keys.add(f"{token}:{position_id}" if token and position_id else token or str(map_key).lower())
    return len(keys)


def _sell_retry_counts(ledger: dict) -> tuple[int, int]:
    positions = ledger.get("positions") if isinstance(ledger.get("positions"), dict) else {}
    open_tokens = {str(token).lower() for token in positions}
    open_position_ids = {
        str(position.get("position_id")).lower()
        for position in positions.values()
        if isinstance(position, dict) and position.get("position_id")
    }
    retries = ledger.get("sell_retry") or {}
    retry_items = retries.items() if isinstance(retries, dict) else enumerate(retries) if isinstance(retries, list) else []
    active = quarantined = 0
    for map_key, item in retry_items:
        if not isinstance(item, dict):
            continue
        token = str(item.get("token") or "").lower()
        position_id = str(item.get("position_id") or "").lower()
        if token not in open_tokens and position_id not in open_position_ids:
            continue
        if item.get("quarantined"):
            quarantined += 1
        elif item.get("next_retry_at") or int(item.get("consecutive_failures") or 0) > 0:
            active += 1
    return active, quarantined

def _sell_metrics(root: Path):
    bridge = _read(root, "real_paper_bridge_state.json", {})
    ledger = _read(root, "real_trade_state.json", {})
    positions = ledger.get("positions") if isinstance(ledger.get("positions"), dict) else {}
    actions = bridge.get("last_actions") if isinstance(bridge.get("last_actions"), list) else []
    evidence = bridge.get("sell_position_evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    decisions = [row for row in actions if isinstance(row, dict) and row.get("action") == "SELL_DECISION"]
    rpc_failures = sum(
        1 for row in evidence.values()
        if isinstance(row, dict) and row.get("failure_category") == "RPC_READ_TIMEOUT"
    )
    retry_entries, quarantined_retries = _sell_retry_counts(ledger)
    return {
        "positions_total": len(positions),
        "positions_evaluated": int(bridge.get("real_positions_evaluated") or 0),
        "positions_skipped": max(0, len(positions) - int(bridge.get("real_positions_evaluated") or 0)),
        "rpc_failures": rpc_failures,
        "sell_decisions": sum(1 for row in decisions if row.get("decision_action") == "SELL"),
        "sell_holds": sum(1 for row in decisions if row.get("decision_action") == "HOLD"),
        "sell_decision_rows": len(decisions),
        "pending_intents": _pending_sell_intent_count(ledger),
        "sell_retry_entries": retry_entries,
        "quarantined_retry_entries": quarantined_retries,
        "failed_sell_intents": sum(
            1 for item in (ledger.get("sell_intents") or {}).values()
            if isinstance(item, dict) and str(item.get("status") or item.get("stage") or "").upper() == "FAILED"
        ) if isinstance(ledger.get("sell_intents") or {}, dict) else 0,
        "sell_health": (bridge.get("sell_health") or {}).get("protection_status")
                       or (bridge.get("sell_health") or {}).get("health") or "UNVERIFIED",
        "position_evidence": evidence,
    }


def record(stage: str, root: str | Path = ".", now: str | None = None, exit_code: int | None = None):
    root = Path(root)
    stamp = now or _now()
    path = root / TRACE_FILE
    data = _read(root, TRACE_FILE, {})
    cycles = data.get("cycles") if isinstance(data.get("cycles"), list) else []

    if stage == "cycle_start":
        cycle = {
            "cycle_id": stamp,
            "worker_sha": os.getenv("WORKER_CODE_SHA") or None,
            "worker_head_sha": os.getenv("GITHUB_SHA") or None,
            "cycle_start": stamp,
        }
        cycles.append(cycle)
        cycles = cycles[-30:]
    else:
        if not cycles:
            cycles.append({
                "cycle_id": stamp,
                "worker_sha": os.getenv("WORKER_CODE_SHA") or None,
                "worker_head_sha": os.getenv("GITHUB_SHA") or None,
                "cycle_start": None,
                "trace_incomplete": True,
            })
        cycle = cycles[-1]
        fields = {
            "sell_start": "sell_stage_start",
            "sell_complete": "sell_stage_completion",
            "whale_start": "whale_discovery_start",
            "market_start": "market_discovery_start",
            "buy_start": "buy_discovery_start",
        }
        if stage not in fields:
            raise ValueError(f"unknown REAL SELL cycle trace stage: {stage}")
        cycle[fields[stage]] = stamp
        if stage == "sell_complete":
            cycle["sell_stage_exit_code"] = exit_code
            cycle.update(_sell_metrics(root))
            if exit_code not in (None, 0):
                cycle["positions_evaluated"] = 0
                cycle["positions_skipped"] = cycle.get("positions_total", 0)
                cycle["rpc_failures"] = 0
                cycle["sell_decisions"] = 0
                cycle["sell_holds"] = 0
                cycle["sell_decision_rows"] = 0
                cycle["pending_intents"] = 0
                cycle["sell_health"] = "UNVERIFIED"
    data["cycles"] = cycles
    data["current"] = cycles[-1]
    data["updated_at"] = stamp
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return data["current"]


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) not in {1, 2}:
        print("usage: python -m tools.real_sell_cycle_trace <cycle_start|sell_start|sell_complete|whale_start|market_start|buy_start> [exit_code]",
              file=sys.stderr)
        return 2
    exit_code = int(args[1]) if len(args) == 2 else None
    record(args[0], exit_code=exit_code)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
