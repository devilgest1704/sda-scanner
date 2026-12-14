"""Use PROTECTION_TEST_DSN only for a disposable database with no journal tables.

CI restart probe, from repo root AFTER the unittest suite (it removes its tables):
  TX=$(PYTHONPATH=. python tests/test_protection_journal.py seed-restart)
  # Restart the actual postgres container with the SAME PGDATA, wait for readiness.
  PYTHONPATH=. python tests/test_protection_journal.py verify-restart "$TX"
The seed creates 001; verification does not migrate or reseed anything.
"""
import os
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier

from protection.journal import Action, Conflict, Fenced, Intent, Journal, Receipt, Recovery
from protection.signer import MockSigner, Role, SignerPolicy, SignRequest, Step


PLAN = Intent("position-7/partial-1", 97453, "0x" + "A1" * 20, "0x" + "b2" * 20,
              2**80 + 17, True, True, Role.SELL, "0x" + "dd" * 20)
OTHER_TOKEN = "0x" + "cd" * 20
POLICY = SignerPolicy(PLAN.chain_id, PLAN.wallet, PLAN.router, "0x"+"ee"*20,
                      frozenset((PLAN.token, OTHER_TOKEN)), 2**96, 2**96)
BLOCK = "0x" + "31" * 32
DSN = os.getenv("PROTECTION_TEST_DSN")
SCHEMA = Path(__file__).resolve().parents[1] / "protection/sql/001_journal.sql"


def request_for(plan, step, amount=None):
    return SignRequest(plan.intent_id, step, plan.intent_id + ":" + step.value,
                       plan.amount_raw if amount is None else amount,
                       plan.router if step is Step.APPROVAL else plan.wallet)


class InputTests(unittest.TestCase):
    def test_exact_raw_amounts_only(self):
        for invalid in (False, 1.5, 0, 2**256):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                replace(PLAN, amount_raw=invalid)
        self.assertEqual(PLAN.wallet, "0x" + "a1" * 20)
        with self.assertRaises(ValueError):
            Receipt("mock:unused", BLOCK, True, 1, -1)

    def test_recovery_never_infers_success_from_a_nonce_or_an_ack(self):
        from protection.journal import _next
        tx = dict(tx_id="mock:pending", nonce=4, success=None, consumed_nonce_seen=None,
                  broadcast_at="ack", accounted=False)
        for observed, expected in ((None, Action.LOOKUP_RECEIPT), (8, Action.REVIEW)):
            self.assertEqual(_next(vars(PLAN), {"approval": dict(tx, consumed_nonce_seen=observed)}),
                             Recovery(expected, Step.APPROVAL, tx["tx_id"], 4))

    def test_only_typed_operations_no_calldata_or_nonce(self):
        signer = MockSigner(Journal("not-used"), POLICY, Role.SELL)
        with self.assertRaises(ValueError):
            signer.prepare(None, {"step": "swap", "data": "0xdead"})
        for field in ("calldata", "nonce"):
            with self.assertRaises(TypeError):
                replace(request_for(PLAN, Step.SWAP), **{field: 1})
        with self.assertRaises(ValueError):
            replace(request_for(PLAN, Step.SWAP), step="approve-anything")

    def test_authorization_is_bound_to_configured_route_and_approved_parameters(self):
        request = request_for(PLAN, Step.SWAP)
        authorize = lambda plan, req, policy, role: Journal._authorize(vars(plan), {}, req, policy, role)
        self.assertEqual(authorize(PLAN, request, POLICY, Role.SELL), POLICY.router)
        for field, value in (("wallet", OTHER_TOKEN), ("chain_id", 1), ("router", OTHER_TOKEN),
                             ("token", POLICY.wallet)):
            with self.subTest(field=field), self.assertRaises(Conflict):
                authorize(replace(PLAN, **{field: value}), request, POLICY, Role.SELL)
        for bad in (replace(request, amount_raw=1), replace(request, recipient=POLICY.router),
                    replace(request, step=Step.BUY)):
            with self.assertRaises(Conflict):
                authorize(PLAN, bad, POLICY, Role.SELL)
        with self.assertRaises(Conflict):
            authorize(PLAN, request, replace(POLICY, max_sell_raw=1), Role.SELL)


def race(*calls):
    """Distinct threads, barrier start; each journal operation opens a real connection."""
    barrier = Barrier(len(calls))

    def run(call):
        barrier.wait(timeout=10)
        try:
            return call()
        except (Conflict, Fenced) as exc:
            return exc
    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        return list(pool.map(run, calls))


@unittest.skipUnless(DSN, "PROTECTION_TEST_DSN not set (optional local PostgreSQL integration)")
class PostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # With a DSN set, missing psycopg, bad credentials or SQL MUST fail.
        import psycopg
        cls.connect = staticmethod(lambda: psycopg.connect(DSN))
        with cls.connect() as db:
            db.execute(SCHEMA.read_text(encoding="utf-8"))
        cls.addClassCleanup(cls.drop_created_tables)

    @classmethod
    def drop_created_tables(cls):
        with cls.connect() as db:
            db.execute("""DROP TABLE public.protection_accounting, public.protection_receipt,
                public.protection_tx, public.protection_intent, public.protection_lease""")

    def setUp(self):
        with self.connect() as db:
            db.execute("""TRUNCATE public.protection_accounting, public.protection_receipt,
                public.protection_tx, public.protection_intent""")
            db.execute("UPDATE public.protection_lease SET holder=NULL")
        self.j = Journal(DSN)
        self.signer = MockSigner(self.j, POLICY, Role.SELL)

    def start_plan(self, **changes):
        self.lease = self.j.acquire("worker", 120)
        self.plan = replace(PLAN, **changes)
        self.j.create_intent(self.lease, self.plan)

    def prepare(self, step, amount=None):
        return self.signer.prepare(self.lease, request_for(self.plan, step, amount))

    def restart(self):
        # No process-local state, signer or lease handle survives.
        self.j.revoke(self.lease)
        self.j = Journal(DSN)
        self.signer = MockSigner(self.j, POLICY, Role.SELL)
        self.lease = self.j.acquire("worker", 120)

    def test_racing_owners_and_expiry_while_waiting_for_row_lock(self):
        results = race(lambda: self.j.acquire("first", 120), lambda: self.j.acquire("second", 120))
        self.assertEqual(sum(isinstance(x, Fenced) for x in results), 1)
        old = next(x for x in results if not isinstance(x, Fenced))
        new = self.j.renew(replace(old, expires_at=datetime.min.replace(tzinfo=timezone.utc)), 120)
        self.assertEqual(new.generation, old.generation)
        # Force DB-time expiry while the renewer is waiting. Using transaction
        # start time instead of clock_timestamp() could resurrect this holder.
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.connect() as blocker:
                blocker.execute("""UPDATE public.protection_lease
                    SET expires_at=clock_timestamp()+interval '1 second'""")
                future = pool.submit(self.j.renew, old, 60)
                blocker.execute("SELECT pg_sleep(1.2)")
            with self.assertRaises(Fenced):
                future.result(timeout=10)
        takeover = self.j.acquire(old.holder, 120)
        self.assertGreater(takeover.generation, old.generation)
        for call in (lambda: self.j.revoke(old), lambda: self.j.create_intent(old, PLAN)):
            with self.assertRaises(Fenced):
                call()
        self.j.revoke(takeover)
        with self.assertRaises(Fenced):
            self.j.renew(takeover, 30)

    def test_crashes_at_every_leg_receipt_and_booking_boundary(self):
        self.start_plan()
        intent_id = self.plan.intent_id
        proceeds = 2**86 + 123
        for index, step in enumerate((Step.APPROVAL, Step.SWAP, Step.UNWRAP)):
            self.assertIn(intent_id, self.j.pending_intents())
            self.assertEqual(self.j.recovery(intent_id), Recovery(Action.PREPARE, step))
            amount = proceeds if step == Step.UNWRAP else self.plan.amount_raw
            tx = self.prepare(step, amount)
            self.assertEqual(tx.amount_raw, amount)
            self.assertEqual(tx.nonce, index)
            if step == Step.SWAP:
                # Crash after mock send, before receipt.
                self.assertTrue(self.signer.broadcast(self.lease, tx.tx_id))
                self.assertFalse(self.signer.broadcast(self.lease, tx.tx_id))
            # Other legs crash after durable preparation, BEFORE acknowledgment.
            stale = self.lease
            self.restart()
            self.assertEqual(self.j.recovery(intent_id),
                             Recovery(Action.LOOKUP_RECEIPT, step, tx.tx_id, index))
            self.assertEqual(self.prepare(step, amount), tx)
            with self.assertRaises(Fenced):
                self.signer.broadcast(stale, tx.tx_id)
            if step != Step.SWAP:
                with self.assertRaises(Conflict):
                    self.signer.broadcast(self.lease, tx.tx_id)
            receipt = Receipt(tx.tx_id, BLOCK, True, self.plan.amount_raw if step == Step.SWAP else 0,
                              proceeds if step == Step.SWAP else 0)
            self.assertTrue(self.j.record_receipt(self.lease, receipt))
            self.restart()
            self.assertFalse(self.j.record_receipt(self.lease, receipt))
            with self.assertRaises(Conflict):
                self.j.record_receipt(self.lease, replace(receipt, block_hash="0x" + "ab"*32))
            if step == Step.SWAP:
                self.assertEqual(self.j.recovery(intent_id).action, Action.ACCOUNT)
                with self.assertRaises(Conflict):
                    self.prepare(Step.UNWRAP, proceeds)
                book = lambda: self.j.account_swap(self.lease, intent_id)
                self.assertCountEqual(race(book, book), [True, False])
                self.restart()
                self.assertFalse(book())
        self.assertEqual(self.j.recovery(intent_id), Recovery(Action.COMPLETE))
        self.assertNotIn(intent_id, self.j.pending_intents())
        with self.connect() as db:
            self.assertEqual(db.execute("""SELECT spent_raw,received_raw FROM
                public.protection_accounting""").fetchall(), [(self.plan.amount_raw, proceeds)])

    def test_racing_requests_nonce_conflict_and_consumed_nonce_quarantine(self):
        self.start_plan(approval=False, unwrap=False)
        other = replace(self.plan, intent_id="second", token=OTHER_TOKEN, role=Role.BUY)
        self.j.create_intent(self.lease, other)
        requests = [request_for(self.plan, Step.SWAP), request_for(other, Step.BUY)]
        signers = {Step.SWAP: self.signer, Step.BUY: MockSigner(self.j, POLICY, Role.BUY)}
        prepare = lambda r: signers[r.step].prepare(self.lease, r)
        results = race(*(lambda r=r: prepare(r) for r in requests))
        self.assertEqual(sum(isinstance(x, Conflict) for x in results), 1)
        winner = next(x for x in results if not isinstance(x, Conflict))
        loser = next(r for r in requests if r != winner.request)
        self.assertEqual(winner.nonce, 0)
        exact = lambda: prepare(winner.request)
        self.assertEqual(race(exact, exact), [winner, winner])
        for changed in (replace(winner.request, amount_raw=19),
                        replace(winner.request, idempotency_key="replacement"), loser):
            with self.assertRaises(Conflict):
                prepare(changed)
        self.j.observe_consumed_nonce(self.lease, winner.tx_id, 19)
        self.restart()
        self.assertEqual(self.j.recovery(winner.request.intent_id).action, Action.REVIEW)
        with self.assertRaises(Conflict):
            self.j.account_swap(self.lease, winner.request.intent_id)
        self.j.record_receipt(self.lease, Receipt(winner.tx_id, BLOCK, False))
        self.assertEqual(self.j.recovery(winner.request.intent_id).action, Action.REVIEW)
        with self.assertRaises(Conflict):
            prepare(replace(loser, idempotency_key=winner.request.idempotency_key))
        self.assertEqual(prepare(loser).nonce, 19)  # includes observed mined high-water mark

    def test_unknown_hash_changed_intent_missing_receipt_and_skipped_steps(self):
        self.start_plan(unwrap=False)
        self.j.create_intent(self.lease, self.plan)
        for plan in (replace(self.plan, amount_raw=1), replace(self.plan, intent_id="another")):
            with self.assertRaises(Conflict):
                self.j.create_intent(self.lease, plan)
        with self.assertRaises(Conflict):
            self.signer.broadcast(self.lease, "mock:absent")
        with self.assertRaises(Conflict):
            self.prepare(Step.SWAP)
        approval = self.prepare(Step.APPROVAL)
        self.j.record_receipt(self.lease, Receipt(approval.tx_id, BLOCK, True))
        swap = self.prepare(Step.SWAP)
        with self.assertRaises(Conflict):
            self.j.record_receipt(self.lease, Receipt(swap.tx_id, BLOCK, True))
        self.j.record_receipt(self.lease, Receipt(swap.tx_id, BLOCK, True, 10, 20))
        self.j.account_swap(self.lease, self.plan.intent_id)
        self.assertEqual(self.j.recovery(self.plan.intent_id), Recovery(Action.COMPLETE))
        with self.assertRaises(Conflict):
            self.prepare(Step.UNWRAP)

    def test_role_confusion_and_duplicate_buy_and_sell(self):
        self.start_plan(approval=False, unwrap=False)
        buy_plan = replace(self.plan, intent_id="buy/1", token=OTHER_TOKEN, role=Role.BUY)
        self.j.create_intent(self.lease, buy_plan)
        buyer = MockSigner(self.j, POLICY, Role.BUY)
        for nonce, (plan, step, signer, confused) in enumerate((
                (self.plan, Step.SWAP, self.signer, buyer),
                (buy_plan, Step.BUY, buyer, self.signer))):
            req = request_for(plan, step)
            with self.assertRaises(Conflict):
                confused.prepare(self.lease, req)
            with self.assertRaises(Conflict):
                signer.prepare(self.lease, replace(req, step=Step.BUY if step is Step.SWAP else Step.SWAP))
            exact = lambda: signer.prepare(self.lease, req)
            first, second = race(exact, exact)
            self.assertEqual(first, second)
            self.assertEqual(first.nonce, nonce)
            with self.assertRaises(Conflict):
                confused.broadcast(self.lease, first.tx_id)
            with self.assertRaises(Conflict):
                signer.prepare(self.lease, replace(req, amount_raw=1))
            self.assertTrue(signer.broadcast(self.lease, first.tx_id))
            self.j.record_receipt(self.lease, Receipt(first.tx_id, BLOCK, True, plan.amount_raw, 100))
            self.assertTrue(self.j.account_swap(self.lease, plan.intent_id))
            self.assertFalse(self.j.account_swap(self.lease, plan.intent_id))
            self.assertEqual(self.j.recovery(plan.intent_id), Recovery(Action.COMPLETE))
            self.assertEqual(exact(), first)


def restart_probe(mode, expected_tx=None):
    import psycopg

    check = unittest.TestCase()
    dsn = os.environ["PROTECTION_TEST_DSN"]
    journal = Journal(dsn)
    signer = MockSigner(journal, POLICY, Role.SELL)
    request = request_for(PLAN, Step.SWAP)
    if mode == "seed-restart":
        with psycopg.connect(dsn) as db:
            db.execute(SCHEMA.read_text(encoding="utf-8"))
        lease = journal.acquire("ci-before-restart", 120)
        journal.create_intent(lease, PLAN)
        approval = signer.prepare(lease, request_for(PLAN, Step.APPROVAL))
        signer.broadcast(lease, approval.tx_id)
        journal.record_receipt(lease, Receipt(approval.tx_id, BLOCK, True))
        pending = signer.prepare(lease, request)
        journal.revoke(lease)
        print(pending.tx_id)
        return
    lease = journal.acquire("ci-after-restart", 120)
    check.assertEqual(journal.pending_intents(), [PLAN.intent_id])
    check.assertEqual(journal.recovery(PLAN.intent_id),
                      Recovery(Action.LOOKUP_RECEIPT, Step.SWAP, expected_tx, 1))
    historical = signer.prepare(lease, request)
    check.assertEqual(historical.tx_id, expected_tx)
    check.assertGreater(lease.generation, historical.generation)
    with check.assertRaises(Conflict):
        signer.broadcast(lease, historical.tx_id)
    check.assertTrue(journal.record_receipt(lease, Receipt(historical.tx_id, BLOCK, True, 17, 1000)))
    check.assertTrue(journal.account_swap(lease, PLAN.intent_id))
    check.assertFalse(journal.account_swap(lease, PLAN.intent_id))
    unwrap = signer.prepare(lease, request_for(PLAN, Step.UNWRAP, 1000))
    check.assertEqual(unwrap.amount_raw, 1000)
    signer.broadcast(lease, unwrap.tx_id)
    journal.record_receipt(lease, Receipt(unwrap.tx_id, BLOCK, True))
    check.assertEqual(journal.recovery(PLAN.intent_id), Recovery(Action.COMPLETE))
    journal.revoke(lease)


if __name__ == "__main__":
    if sys.argv[1:] == ["seed-restart"]:
        restart_probe("seed-restart")
    elif len(sys.argv) == 3 and sys.argv[1] == "verify-restart":
        restart_probe("verify-restart", sys.argv[2])
    else:
        unittest.main()
