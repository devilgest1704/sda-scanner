"""Standalone shadow worker. No signing adapter or live ledger writer can be configured."""
import argparse
import json
import logging
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

import requests

import real_market_price as market
import real_trading_config as config
import swing_sell_v2 as v2
from protection.reader import Reader, address


def utcnow():
    return datetime.now(timezone.utc)


def atomic_json(path, value):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(value, f, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)


def observe_transfers(accounting, state, chain, head, cursor):
    baseline = int(accounting["blockchain_range"]["latest_block"])
    tip = int(head["number"], 16)
    if not 0 <= baseline <= tip:
        raise ValueError("invalid accounting cursor")
    if cursor and (cursor["wallet"] != chain.wallet or not chain.canonical(
            {"number": hex(cursor["height"]), "hash": cursor["hash"]})):
        raise ValueError("wallet cursor requires reconciliation")
    start = max(baseline, cursor["height"] if cursor else baseline) + 1
    end = min(start + 999, tip)
    records = { (r["tx"], r["log_index"]): r for r in (cursor or {}).get("unclassified", [])
               if r["block"] > baseline}
    known = {str(r.get("tx") or r.get("tx_hash") or "").lower() for r in state["trades"]}
    if start <= end:
        boundary = chain.block_hash(end)
        for r in chain.wallet_transfers(start, end):
            records[(r["tx"], r["log_index"])] = r
        if chain.block_hash(end) != boundary:
            raise ValueError("wallet transfer range reorganized")
    else:
        boundary = head["hash"]
    # A transfer alone never establishes who traded, cost basis or realized proceeds.
    return {"wallet": chain.wallet, "height": end, "hash": boundary, "caught_up": end == tip,
            "unclassified": [r for (tx, _), r in records.items() if tx not in known]}


def cycle(directory, chain, now=utcnow, cursor=None):
    # Resolve the current bundle once. Operators publish immutable directories by symlink swap.
    bundle = directory.resolve(strict=True)
    state = load_json(bundle / "real_trade_state.json")
    accounting = load_json(bundle / "real_accounting_state.json")
    if address(accounting["wallet"]) != chain.wallet or int(accounting["chain_id"]) != 97453:
        raise ValueError("snapshot wallet/chain mismatch")
    analysis = market.load_market_snapshot(bundle / "market_analysis.json")
    positions = state["positions"]
    block = chain.head()
    block_at = datetime.fromtimestamp(int(block["timestamp"], 16), timezone.utc)
    if not 0 <= (now() - block_at).total_seconds() <= 300:
        raise ValueError("stale RPC head")
    discovery_error = None
    try:
        next_cursor = observe_transfers(accounting, state, chain, block, cursor)
    except (OSError, ValueError, KeyError, TypeError, requests.RequestException) as exc:
        next_cursor, discovery_error = cursor, type(exc).__name__
    pending = {}
    for book in ("pending_buys", "pending_sells"):
        for token, intent in state[book].items():
            hashes = {k: intent[k] for k in ("tx_hash", "swap_tx", "approval_tx", "unwrap_tx")
                      if intent.get(k)}
            pending.setdefault(address(token), {})[book] = {
                "stage": intent.get("stage"), "intent_id": intent.get("sell_intent_id"),
                "receipts": {k: chain.receipt_status(v, block) for k, v in hashes.items()},
            }
    fifo = {address(p["token"]) for p in accounting["open_positions"]}

    def inspect(pair):
        token, p = pair
        token = address(token)
        row = {"token": token, "position_id": p.get("position_id") or p.get("buy_tx"),
               "reconciled": False, "decision": None}
        try:
            qty = int(p.get("remaining_quantity", p.get("token_amount_raw")))
            wallet_qty = chain.balance(token, block)
            row.update(tracked_raw=str(qty), wallet_raw=str(wallet_qty))
            if token in pending:
                return dict(row, status="PENDING_INTENT")
            if wallet_qty != qty:
                return dict(row, status="UNRESOLVED_ACQUISITION" if wallet_qty > qty
                            else "UNRESOLVED_DISPOSAL")
            row["reconciled"] = True
            basis = market.decimal_price(p.get("remaining_cost_basis", p.get("amount_sda", p.get("cost_sda"))))
            if (not basis or qty <= 0 or p.get("cost_basis_status") in {"UNKNOWN", "UNRESOLVED"}
                    or p.get("sellManagementEnabled") is False):
                return dict(row, status="UNRESOLVED_BASIS")
            row["basis"] = str(basis)
            decimals = chain.decimals(token, block)
            mark = market.resolve_market_price(token, analysis, now=now(),
                       supabase_lookup=market.newest_supabase_price,
                       reference_quote_lookup=lambda t: chain.reference(t, decimals, block))
            if not mark or not 0 <= (now() - market.parse_timestamp(mark["timestamp"])).total_seconds() <= 300:
                return dict(row, status="STALE_PRICE")
            price = Decimal(str(mark["price_sda"]))
            if config.is_dust_quantity(qty, decimals, basis, price):
                return dict(row, status="DUST_ONLY")
            migrated = market.parse_timestamp(state.get("sell_migration_observation_started_at"))
            if migrated and market.parse_timestamp(mark["timestamp"]) <= migrated:
                return dict(row, status="PRE_MIGRATION_PRICE")
            entry = basis / (Decimal(qty) / Decimal(10)**decimals)
            decision = v2.decide(v2.update_trailing_peak(p, price), price / entry - 1, price)
            return dict(row, status="EVALUATED", mark=mark, decision=decision, evaluated_at=now().isoformat())
        except (ValueError, KeyError, TypeError, ArithmeticError, requests.RequestException) as exc:
            return dict(row, status="READ_ERROR", error=type(exc).__name__)

    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(inspect, positions.items()))
    if not chain.canonical(block):
        raise ValueError("RPC block changed; discard cycle")
    unknown = sorted(fifo - {r["token"] for r in rows})
    return {"block": block["number"], "block_hash": block["hash"], "positions": rows,
            "snapshot": bundle.name, "accounting_only_tokens": unknown,
            "managed_positions": len(rows), "fresh_evaluated": sum(r["status"] == "EVALUATED" for r in rows),
            "stale_price": sum(r["status"] == "STALE_PRICE" for r in rows),
            "unresolved_basis": sum(r["status"] == "UNRESOLVED_BASIS" for r in rows),
            "pending_intents": sum(len(steps) for steps in pending.values()), "pending": pending,
            "transfer_cursor": next_cursor, "discovery_error": discovery_error,
            "wallet_consistent": bool(next_cursor and not discovery_error and next_cursor["caught_up"]
                                      and not next_cursor["unclassified"] and not unknown and not pending
                                      and all(r["reconciled"] for r in rows))}


def loop(run_cycle, publish, clock=time.monotonic, sleep=time.sleep, once=False):
    while True:
        start = clock()
        try:
            publish(run_cycle(), None)
        except (OSError, ValueError, KeyError, TypeError, InvalidOperation, requests.RequestException) as exc:
            logging.error("shadow cycle failed: %s", type(exc).__name__)
            publish(None, type(exc).__name__)
        if once:
            return
        sleep(max(0, 60 - (clock() - start)))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--once", action="store_true")
    args = p.parse_args()
    if os.getenv("REAL_TRADING_PRIVATE_KEY") or config.REAL_TRADING_ENABLED:
        p.error("shadow requires a keyless, trading-disabled environment")
    from subprocess import check_output
    release = Path(__file__).resolve().parents[1]
    revision = check_output(["git", "-c", f"safe.directory={release}", "rev-parse", "HEAD"], cwd=release,
                            text=True).strip()
    if revision != os.environ["PROTECTION_CODE_SHA"]:
        p.error("installed revision differs from pinned release")
    output = Path(os.environ["PROTECTION_OUTPUT"]).resolve()
    directory = Path(os.environ["PROTECTION_BUNDLE"])
    if output == directory.resolve() or output.is_relative_to(directory.resolve()):
        p.error("shadow output must be separate from input")
    output.mkdir(exist_ok=True, parents=True)
    chain = Reader(os.environ["PROTECTION_READ_RPC"], os.environ["PROTECTION_WALLET"])
    health = {"worker_instance_id": str(uuid.uuid4()), "worker_code_sha": revision,
              "worker_started_at": utcnow().isoformat(), "mode": "READ_ONLY", "signer_lease_status": "NONE",
              "last_wallet_reconciliation_at": None, "last_real_sell_evaluation_at": None}
    coverage = {}
    cursor_path = output / "wallet-cursor.json"
    cursor = load_json(cursor_path) if cursor_path.exists() else None

    def publish(report, error):
        nonlocal cursor
        stamp = utcnow().isoformat()
        health.update(last_heartbeat_at=stamp, cycle_error=error, cycle_ok=report is not None)
        if report is not None:
            health.update(report)
            if report["transfer_cursor"] and not report["discovery_error"]:
                cursor = report["transfer_cursor"]
                atomic_json(cursor_path, cursor)
            if report["wallet_consistent"]:
                health["last_wallet_reconciliation_at"] = stamp
            for r in report["positions"]:
                if r["status"] == "EVALUATED":
                    coverage[r["position_id"] or r["token"]] = r["evaluated_at"]
            if report["fresh_evaluated"] == report["managed_positions"] and report["wallet_consistent"]:
                health["last_real_sell_evaluation_at"] = stamp
        health["last_evaluated_by_position"] = coverage
        with (output / (stamp[:10] + ".jsonl")).open("a", encoding="utf-8") as f:
            f.write(json.dumps(health, allow_nan=False) + "\n")
        atomic_json(output / "health.json", health)

    loop(lambda: cycle(directory, chain, cursor=cursor), publish, once=args.once)


if __name__ == "__main__":
    main()
