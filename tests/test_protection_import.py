import copy
import hashlib
import json
import os
import unittest
from decimal import Decimal
from pathlib import Path

from protection import migrate


TOKEN = "0x" + "12" * 20
WALLET = "0x" + "34" * 20
BLOCK_HASH = "0x" + "56" * 32
RAW = 123456789012345678901234567890123456789
COST = "19.010000000000000000000000000000000007"


def fixture():
    position = {
        "token": TOKEN, "source": "MANUAL", "sellManagementEnabled": True,
        "remaining_quantity": RAW, "remaining_cost_basis": COST, "trailing_armed": False,
        "highest_price_since_trailing_activation": COST,
        "buy_lots": [{"source": "BOT", "quantity_raw": str(RAW), "cost_basis_sda": COST}],
    }
    trade = {
        "positions": {TOKEN: position}, "trades": [{"tx": "repeated"}, {"tx": "repeated"}],
        "pending_sells": {TOKEN: {"status": "UNKNOWN_BROADCAST", "nonce": 3}},
    }
    accounting = {
        "wallet": WALLET, "chain_id": 97453, "blockchain_range": {"latest_block": 100},
        "open_positions": [
            {"token": TOKEN, "quantity": "123456789012345678901.234567890123456788", "decimals": 18},
            {"token": TOKEN, "quantity": "0.000000000000000001", "decimals": 18},
        ],
        "sell_transactions": [], "buy_transactions": [],
    }
    bridge = {"paper_positions": [], "pending_buy": [TOKEN], "pending_sell": [],
              "legacy_pending_sell": [{"token": TOKEN, "reason": "archived"}]}
    docs = {key: json.dumps(val).encode() for key, val in (
        ("trade", trade), ("accounting", accounting), ("bridge", bridge))}
    # Include BOM, whitespace and an unquoted high-precision numeric literal.
    docs["trade"] = b"\xef\xbb\xbf" + docs["trade"][:-1] + b', "daily_realized_pnl_sda":' + COST.encode() + b"}\r\n"
    evidence = {
        "fingerprint": migrate.inspect_inputs(docs)[2], "wallet": WALLET, "chain_id": 97453,
        "block_number": 100, "block_hash": BLOCK_HASH,
        "header": {"method": "eth_getBlockByNumber", "params": ["0x64", False],
                   "result": {"number": "0x64", "hash": BLOCK_HASH}},
        "calls": [{"method": "eth_call", "params": [
            {"to": TOKEN, "data": "0x70a08231" + WALLET[2:].zfill(64)},
            {"blockHash": BLOCK_HASH, "requireCanonical": True}], "result": f"0x{RAW:064x}"}],
    }
    return docs, evidence


class EvidenceTests(unittest.TestCase):
    def test_exact_capture_and_one_unit_shortfall(self):
        docs, evidence = fixture()
        report = migrate.verify_quantities(docs, evidence)
        self.assertTrue(report["matches_capture"])
        self.assertEqual(report["tokens"][0]["lots_raw"], str(RAW))
        evidence["calls"][0]["result"] = f"0x{RAW - 1:064x}"
        report = migrate.verify_quantities(docs, evidence)
        self.assertFalse(report["matches_capture"])
        self.assertEqual(report["tokens"][0]["status"], "mismatch")
        evidence["calls"] = []
        self.assertEqual(migrate.verify_quantities(docs, evidence)["tokens"][0]["status"], "missing")

    def test_rejects_unbound_or_ambiguous_evidence(self):
        docs, evidence = fixture()
        changes = [
            lambda e: e.update(chain_id=1), lambda e: e.update(wallet=TOKEN),
            lambda e: e.update(block_number=99), lambda e: e.update(fingerprint="unbound"),
            lambda e: e["header"]["result"].update(hash="0x" + "00"*32),
            lambda e: e["calls"][0]["params"].__setitem__(1, "latest"),
            lambda e: e["calls"][0]["params"][0].update(data="0x70a08231" + "00"*32),
            lambda e: e["calls"][0]["params"].append({"stateDiff": {}}),
            lambda e: e["calls"].append(e["calls"][0]),
        ]
        for change in changes:
            with self.subTest(change=change):
                mutated = copy.deepcopy(evidence)
                change(mutated)
                with self.assertRaises(ValueError):
                    migrate.verify_quantities(docs, mutated)

    def test_unrepresentable_accounting_lot_is_not_rounded(self):
        docs, evidence = fixture()
        docs["accounting"] = docs["accounting"].replace(b'0.000000000000000001"', b'0.0000000000000000001"')
        evidence["fingerprint"] = migrate.inspect_inputs(docs)[2]
        with self.assertRaises(ValueError):
            migrate.verify_quantities(docs, evidence)

    def test_ambiguous_documents_rejected(self):
        docs, _ = fixture()
        for trade in (b'{"positions":{},"trades":[],"positions":{}}',
                      b'{"positions":{},"trades":[],"bad":NaN}',
                      b'{"positions":{"token":{"profit_partial_done":"false"}},"trades":[]}'):
            with self.subTest(trade=trade), self.assertRaises(ValueError):
                migrate.inspect_inputs(dict(docs, trade=trade))


@unittest.skipUnless(os.environ.get("PROTECTION_TEST_DSN"), "requires disposable PostgreSQL")
class PostgresImportTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        self.conn = psycopg.connect(os.environ["PROTECTION_TEST_DSN"])
        self.addCleanup(self.conn.close)
        # Everything, including schema changes, is rolled back on close.
        ddl = Path(migrate.__file__).with_name("sql") / "002_import.sql"
        self.conn.execute(ddl.read_text(encoding="utf-8"))

    def test_repeat_archive_and_typed_projections(self):
        docs, _ = fixture()
        self.assertEqual(migrate.stage(self.conn, "checkpoint", docs), "staged")
        self.assertEqual(migrate.stage(self.conn, "checkpoint", docs), "unchanged")
        q = self.conn.execute
        originals = q("SELECT source, original, sha256 FROM protection_import.documents "
                      "WHERE dataset='checkpoint'").fetchall()
        self.assertEqual({k: v for k, v, _ in originals}, docs)
        self.assertTrue(all(hashlib.sha256(v).hexdigest() == h for _, v, h in originals))
        self.assertEqual(q("SELECT reported_owner, remaining_quantity_raw, remaining_cost_basis_sda, "
                           "trailing_peak, profit_partial_done, trailing_armed FROM protection_import.positions "
                           "WHERE dataset='checkpoint'").fetchone(),
                         ("MANUAL", RAW, Decimal(COST), Decimal(COST), None, False))
        self.assertEqual(q("SELECT reported_owner, quantity_raw FROM protection_import.lots WHERE "
                           "dataset='checkpoint' AND collection='trade.buy_lots'").fetchone(), ("BOT", RAW))
        self.assertEqual(q("SELECT daily_realized_pnl_sda FROM protection_import.pnl WHERE "
                           "dataset='checkpoint' AND source='trade'").fetchone(), (Decimal(COST),))
        self.assertEqual(q("SELECT ordinal FROM protection_import.history WHERE dataset='checkpoint' "
                           "AND tx='repeated' ORDER BY ordinal").fetchall(), [(1,), (2,)])
        self.assertEqual(q("SELECT token,collection FROM protection_import.pending WHERE dataset='checkpoint' "
                           "ORDER BY collection").fetchall(),
                         [(TOKEN, k) for k in ("legacy_pending_sell", "pending_buy", "pending_sells")])
        for name, new in (("other", docs), ("checkpoint", dict(docs, bridge=docs["bridge"] + b"\n"))):
            with self.assertRaisesRegex(ValueError, "conflict"):
                migrate.stage(self.conn, name, new)
        self.assertEqual(migrate.stage(self.conn, "checkpoint", docs), "unchanged")

    def test_projection_failure_rolls_back_whole_dataset(self):
        import psycopg
        docs, _ = fixture()
        malformed = docs["trade"].replace(b'"remaining_cost_basis": "' + COST.encode(), b'"remaining_cost_basis": "invalid')
        with self.assertRaises(psycopg.DataError):
            migrate.stage(self.conn, "retry", dict(docs, trade=malformed))
        self.assertEqual(migrate.stage(self.conn, "retry", docs), "staged")
