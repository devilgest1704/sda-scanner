import os
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from protection.journal import Journal, Receipt
from protection.lots import apply_confirmed, plan
from protection.signer import MockSigner, Role, SignerPolicy, SignRequest, Step


@pytest.mark.skipif(not os.getenv("PROTECTION_TEST_DSN"), reason="disposable PostgreSQL required")
def test_confirmed_partial_books_only_deciding_lot_and_only_once():
    import psycopg
    dsn = os.environ["PROTECTION_TEST_DSN"]
    sql = Path(__file__).resolve().parents[1] / "protection/sql"
    wallet, token, router, wrapped = ["0x" + c*40 for c in "1234"]
    with psycopg.connect(dsn) as db:
        db.execute((sql / "001_journal.sql").read_text())
        db.execute((sql / "003_managed_lots.sql").read_text())
        for owner, qty, cost in [("BOT", 100, "20"), ("MANUAL", 50, "15")]:
            db.execute("""INSERT INTO protection_lot (chain_id,wallet,token,lot_id,origin,decimals,
                remaining_raw,basis_sda,partial_done,trailing_armed) VALUES
                (97453,%s,%s,%s,%s,0,%s,%s,false,false)""", (wallet, token, owner, owner, qty, cost))
    try:
        journal = Journal(dsn)
        lease = journal.acquire("stage", 120)
        def signal(lot, price):
            return plan(journal, lease, lot, Decimal(price), datetime.now(timezone.utc), 150, router,
                        approval=False, unwrap=False)
        assert signal("MANUAL", ".30")["action"] == "HOLD"
        assert journal.pending_intents() == []
        decision = signal("BOT", ".25")
        intent = decision["intent_id"]
        assert decision["amount_raw"] == 20
        signer = MockSigner(journal, SignerPolicy(97453, wallet, router, wrapped, frozenset({token}), 100, 100),
                            Role.SELL)
        prepared = signer.prepare(lease, SignRequest(intent, Step.SWAP, "stage-request", 20, wallet))
        signer.broadcast(lease, prepared.tx_id)
        journal.record_receipt(lease, Receipt(prepared.tx_id, "0x" + "0"*64, True, 20, 5*10**18))
        assert journal.account_swap(lease, intent)
        assert apply_confirmed(journal, lease, intent)
        assert not apply_confirmed(journal, lease, intent)
        with psycopg.connect(dsn) as db:
            assert db.execute("""SELECT lot_id,remaining_raw,basis_sda,realized_sda,partial_done,trailing_armed
                FROM protection_lot ORDER BY lot_id""").fetchall() == [
                    ("BOT", 80, 16, 1, True, True), ("MANUAL", 50, 15, 0, False, False)]
    finally:
        with psycopg.connect(dsn) as db:
            db.execute("""DROP TABLE protection_lot_application,protection_lot_decision,protection_lot,
                        protection_accounting,protection_receipt,protection_tx,protection_intent,protection_lease""")
