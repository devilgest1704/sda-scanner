"""Offline legacy-state rehearsal. Nothing here loads on worker startup.

Run ``python -m protection.migrate {inspect,verify,stage} --help``.
All commands require explicit --trade, --accounting and --bridge paths.
First apply sql/002_import.sql to a separate disposable/staging database.
Only `stage --dataset NAME --stage-service NAME` connects to PostgreSQL
(an operator-configured libpq service restricted to protection_import).

`verify --evidence FILE` makes no connection. It compares both position raw
units and accounting open-lot totals against supplied read-only captures:

  {"fingerprint":"<inspect output>", "chain_id":97453, "wallet":"0x...",
   "block_number":123, "block_hash":"0x...64 hex digits...",
   "header":{"method":"eth_getBlockByNumber","params":["0x7b",false],
             "result":{"number":"0x7b","hash":"0x...same block hash..."}},
   "calls":[{"method":"eth_call","params":[{"to":"0xTOKEN",
     "data":"0x70a08231<64 hex digits: left-padded wallet>"},
     {"blockHash":"0x...","requireCanonical":true}],"result":"0x<64 hex>"}]}

Supply a frozen, independently anchored checkpoint. blockchain_range.latest_block
may describe the last indexed transaction, NOT an as-of block for all files.
A match is equality with the supplied capture, not authentication, finality,
wallet-wide completeness, proof of lot ownership, or permission to execute.
"""
import argparse
import hashlib
import json
import re
from decimal import Decimal
from pathlib import Path


SOURCES = ("trade", "accounting", "bridge")
REQUIRED = {
    "trade": {"positions": dict, "trades": list},
    "accounting": {"open_positions": list, "buy_transactions": list, "sell_transactions": list},
    "bridge": {"paper_positions": list, "pending_buy": list, "pending_sell": list},
}
NORMALIZED = ("positions", "lots", "history", "pending", "pnl")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError("non-finite JSON number")


def _parse(raw):
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique,
                      parse_float=Decimal, parse_constant=_invalid_constant)


def inspect_inputs(originals):
    """Validate identities/shapes and hash the exact bytes (not reserialized JSON)."""
    if set(originals) != set(SOURCES):
        raise ValueError("expected exactly trade, accounting and bridge")
    bodies = {}
    hashes = {}
    for source in SOURCES:
        body = _parse(originals[source])
        if not isinstance(body, dict) or any(
            not isinstance(body.get(key), typ) for key, typ in REQUIRED[source].items()
        ):
            raise ValueError(f"unrecognized {source} document")
        bodies[source] = body
        hashes[source] = hashlib.sha256(originals[source]).hexdigest()
    for position in bodies["trade"]["positions"].values():
        if not isinstance(position, dict):
            raise ValueError("expected position object")
        for flag in ("profit_partial_done", "trailing_armed"):
            if position.get(flag) is not None and type(position[flag]) is not bool:
                raise ValueError(f"invalid position flag: {flag}")
    manifest = json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()
    return bodies, hashes, hashlib.sha256(manifest).hexdigest()


def stage(conn, dataset, originals):
    """Atomically stage or confirm an identical run; never repair or overwrite it."""
    if not dataset.strip():
        raise ValueError("dataset name is required")
    _, hashes, fingerprint = inspect_inputs(originals)
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(
            "INSERT INTO protection_import.datasets(dataset,fingerprint) VALUES (%s,%s) "
            "ON CONFLICT DO NOTHING RETURNING dataset", (dataset, fingerprint))
        if cur.fetchone() is None:
            cur.execute("SELECT fingerprint FROM protection_import.datasets WHERE dataset=%s",
                        (dataset,))
            existing = cur.fetchone()
            cur.execute("SELECT source,sha256 FROM protection_import.documents WHERE dataset=%s",
                        (dataset,))
            if existing != (fingerprint,) or dict(cur.fetchall()) != hashes:
                raise ValueError("dataset name, fingerprint or original documents conflict")
            return "unchanged"
        for source in SOURCES:
            raw = originals[source]
            cur.execute(
                "INSERT INTO protection_import.documents(dataset,source,original,body) "
                "VALUES (%s,%s,%s,%s::jsonb)", (dataset, source, raw, raw.decode("utf-8-sig")))
        # Evaluate the typed projections before committing any originals; a bad
        # legacy decimal or collection shape must not leave a half-usable import.
        for name in NORMALIZED:
            cur.execute(f"SELECT count(to_jsonb(r)) FROM protection_import.{name} r WHERE dataset=%s",
                        (dataset,))
        return "staged"


def _address(value):
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
        raise ValueError("invalid or missing EVM address")
    return value.lower()


def _raw_units(value, decimals=0):
    """Scale using integers, not the ambient Decimal arithmetic precision."""
    if type(decimals) is not int or not 0 <= decimals <= 255:
        raise ValueError("invalid token decimals")
    if not isinstance(value, (str, int, Decimal)) or isinstance(value, bool):
        raise ValueError("missing or invalid quantity")
    if not re.fullmatch(r"[+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", str(value)):
        raise ValueError("quantity must be a nonnegative decimal")
    number = Decimal(value)
    if not number:
        return 0
    if not 0 <= number.adjusted() + decimals <= 77:
        raise ValueError("quantity outside raw uint256 scale")
    num, den = number.as_integer_ratio()
    raw, rem = divmod(num * 10**decimals, den)
    if rem or raw >= 2**256:
        raise ValueError("quantity not representable in raw uint256 units")
    return raw


def verify_quantities(originals, evidence):
    """Fail closed on identity/coverage/unit ambiguity; never contacts an RPC."""
    bodies, _, fingerprint = inspect_inputs(originals)
    acct = bodies["accounting"]
    wallet = _address(acct.get("wallet"))
    block = acct.get("blockchain_range", {}).get("latest_block")
    chain = acct.get("chain_id")
    block_hash = evidence.get("block_hash")
    if (fingerprint != evidence.get("fingerprint") or wallet != _address(evidence.get("wallet"))
            or type(chain) is not int or chain <= 0 or type(evidence.get("chain_id")) is not int
            or chain != evidence["chain_id"] or type(block) is not int or block < 0
            or type(evidence.get("block_number")) is not int or block != evidence["block_number"]
            or not isinstance(block_hash, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", block_hash)):
        raise ValueError("evidence does not identify this dataset, chain, wallet and block")
    header = evidence.get("header")
    if (not isinstance(header, dict) or header.get("method") != "eth_getBlockByNumber"
            or "error" in header or header.get("params") != [hex(block), False]
            or header["params"][1] is not False or not isinstance(header.get("result"), dict)
            or header["result"].get("number") != hex(block) or header["result"].get("hash") != block_hash):
        raise ValueError("header does not bind the block number and hash")
    positions = {}
    for key, row in bodies["trade"]["positions"].items():
        token = _address(key)
        if token in positions or token != _address(row.get("token", key)):
            raise ValueError("duplicate or inconsistent trade position token")
        raw = _raw_units(row.get("remaining_quantity", row.get("token_amount_raw")))
        if "token_amount_raw" in row and _raw_units(row["token_amount_raw"]) != raw:
            raise ValueError("inconsistent trade position raw quantities")
        positions[token] = raw
    lots = {}
    scales = {}
    for row in acct["open_positions"]:
        token = _address(row.get("token"))
        decimals = row.get("decimals")
        raw = _raw_units(row.get("quantity"), decimals)
        if scales.setdefault(token, decimals) != decimals:
            raise ValueError("conflicting decimals across lots")
        lots[token] = lots.get(token, 0) + raw

    balances = {}
    calldata = "0x70a08231" + wallet[2:].zfill(64)
    if not isinstance(evidence.get("calls"), list):
        raise ValueError("expected balanceOf calls")
    for call in evidence["calls"]:
        if not isinstance(call, dict):
            raise ValueError("expected eth_call record")
        params = call.get("params")
        if (call.get("method") != "eth_call" or "error" in call or not isinstance(params, list)
                or len(params) != 2 or not isinstance(params[0], dict)
                or params[1] != {"blockHash": block_hash, "requireCanonical": True}
                or params[1]["requireCanonical"] is not True
                or set(params[0]) != {"to", "data"} or not isinstance(params[0]["data"], str)
                or params[0]["data"].lower() != calldata):
            raise ValueError("expected wallet balanceOf pinned to canonical block hash")
        token = _address(params[0]["to"])
        result = call.get("result")
        if token in balances or not isinstance(result, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", result):
            raise ValueError("duplicate or invalid balanceOf result")
        balances[token] = int(result, 16)
    rows = []
    for token in sorted(positions.keys() | lots.keys() | balances.keys()):
        values = (positions.get(token), lots.get(token), balances.get(token))
        status = "missing" if None in values else "match" if len(set(values)) == 1 else "mismatch"
        rows.append(dict(token=token, status=status, **dict(zip(
            ("position_raw", "lots_raw", "balance_raw"),
            (None if v is None else str(v) for v in values)))))
    return {"fingerprint": fingerprint, "block_number": block, "block_hash": block_hash,
            "chain_id": chain, "wallet": wallet, "tokens": rows,
            "matches_capture": bool(rows) and all(row["status"] == "match" for row in rows)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("inspect", "stage", "verify"):
        cmd = commands.add_parser(name)
        for source in SOURCES:
            cmd.add_argument("--" + source, type=Path, required=True)
        if name == "stage":
            cmd.add_argument("--dataset", required=True)
            cmd.add_argument("--stage-service", required=True, help="restricted staging libpq service name")
        if name == "verify":
            cmd.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args(argv)
    originals = {key: getattr(args, key).read_bytes() for key in SOURCES}
    if args.command == "inspect":
        _, hashes, fingerprint = inspect_inputs(originals)
        report = {"sha256": hashes, "fingerprint": fingerprint}
    elif args.command == "verify":
        report = verify_quantities(originals, _parse(args.evidence.read_bytes()))
    else:
        import psycopg
        if not args.stage_service.strip():
            parser.error("--stage-service cannot be empty")
        with psycopg.connect(service=args.stage_service) as conn:
            report = {"result": stage(conn, args.dataset, originals)}
    print(json.dumps(report, sort_keys=True))
    return 2 if report.get("matches_capture") is False else 0


if __name__ == "__main__":
    raise SystemExit(main())
