"""PostgreSQL staging journal; no JSON fallback, network signer or chain client.

Each mutator owns its connection and commit. The singleton row serializes ALL
authority changes and sign/ack/book transitions. Check wall time after locking,
not transaction start time (a transaction may have waited behind a prior owner).
"""
from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from .signer import Prepared, Role, SignerPolicy, SignRequest, Step


class Fenced(RuntimeError):
    """Lease busy, expired, revoked or replaced."""


class Conflict(RuntimeError):
    """Evidence or requested transition incompatible with durable history."""


@dataclass(frozen=True)
class Lease:
    holder: str
    generation: int
    expires_at: datetime  # diagnostic only; the database decides validity


def _uint(value, maximum, minimum=0):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"expected integer from {minimum} to {maximum}")


def _label(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ValueError("expected non-empty identifier of at most 256 characters")


_BIGINT = 2**63 - 1
_U256 = 2**256 - 1


@dataclass(frozen=True)
class Intent:
    intent_id: str  # stable identifier for ONE decision, including across restart
    chain_id: int
    wallet: str
    token: str
    amount_raw: int
    approval: bool
    unwrap: bool
    role: Role
    router: str

    def __post_init__(self):
        _label(self.intent_id)
        _uint(self.chain_id, _BIGINT, 1)
        _uint(self.amount_raw, _U256, 1)
        if type(self.role) is not Role or (self.role is Role.BUY and (self.approval or self.unwrap)):
            raise ValueError("invalid role or buy plan")
        for key in ("wallet", "token", "router"):
            address = getattr(self, key)
            if not isinstance(address, str) or not re.fullmatch("0x[0-9a-fA-F]{40}", address):
                raise ValueError(f"invalid {key} address")
            object.__setattr__(self, key, address.lower())
        if type(self.approval) is not bool or type(self.unwrap) is not bool:
            raise ValueError("approval and unwrap must be booleans")


@dataclass(frozen=True)
class Receipt:
    """Mock finalized observation. Swap deltas are raw units from this tx only."""

    tx_id: str
    block_hash: str
    success: bool
    spent_raw: int = 0
    received_raw: int = 0

    def __post_init__(self):
        if not re.fullmatch("0x[0-9a-f]{64}", self.block_hash):
            raise ValueError("expected canonical block hash")
        if type(self.success) is not bool:
            raise ValueError("expected boolean status")
        _uint(self.spent_raw, _U256)
        _uint(self.received_raw, _U256)


class Action(str, Enum):
    PREPARE = "prepare"
    LOOKUP_RECEIPT = "lookup_receipt"  # includes crash before broadcast acknowledgement
    ACCOUNT = "account"
    REVIEW = "review"  # never automatically replace or reuse this nonce
    COMPLETE = "complete"


@dataclass(frozen=True)
class Recovery:
    action: Action
    step: Step | None = None
    tx_id: str | None = None
    nonce: int | None = None


def _next(intent, txs):
    steps = ([Step.BUY] if intent["role"] == Role.BUY else
             ([Step.APPROVAL] if intent["approval"] else []) + [Step.SWAP])
    if intent["unwrap"]:
        steps.append(Step.UNWRAP)
    for step in steps:
        tx = txs.get(step.value)
        if tx is None:
            return Recovery(Action.PREPARE, step)
        args = (step, tx["tx_id"], tx["nonce"])
        if tx["success"] is None:
            return Recovery(Action.LOOKUP_RECEIPT if tx["consumed_nonce_seen"] is None
                            else Action.REVIEW, *args)
        if not tx["success"]:
            return Recovery(Action.REVIEW, *args)
        if step in (Step.SWAP, Step.BUY) and not tx["accounted"]:
            return Recovery(Action.ACCOUNT, *args)
    return Recovery(Action.COMPLETE)


class Journal:
    def __init__(self, dsn: str):
        if not dsn:
            raise ValueError("explicit database DSN required")
        self._dsn = dsn

    def _connect(self):
        import psycopg
        from psycopg.rows import dict_row

        return psycopg.connect(self._dsn, row_factory=dict_row)

    @staticmethod
    def _lock(db):
        if not db.execute("SELECT singleton FROM public.protection_lease "
                          "WHERE singleton FOR UPDATE").fetchone():
            raise Fenced("lease not initialized")

    @staticmethod
    def _check(db, lease):
        if not db.execute("""
            SELECT 1 FROM public.protection_lease WHERE singleton AND holder=%s
            AND generation=%s AND expires_at > clock_timestamp()
            """, (lease.holder, lease.generation)).fetchone():
            raise Fenced("lease expired, revoked or replaced")

    @contextmanager
    def _writer(self, lease):
        with self._connect() as db:
            db.execute("SET LOCAL synchronous_commit = on")
            self._lock(db)
            self._check(db, lease)
            yield db
            self._check(db, lease)  # rollback if a blocked write outlasted the lease

    def acquire(self, holder: str, ttl_seconds: int) -> Lease:
        _label(holder)
        _uint(ttl_seconds, 86400, 1)
        with self._connect() as db:
            db.execute("SET LOCAL synchronous_commit = on")
            self._lock(db)
            row = db.execute("""
                UPDATE public.protection_lease SET holder=%s, generation=generation+1,
                  expires_at=clock_timestamp()+%s*interval '1 second'
                WHERE singleton AND (holder IS NULL OR expires_at <= clock_timestamp())
                RETURNING holder,generation,expires_at
                """, (holder, ttl_seconds)).fetchone()
            if not row:
                raise Fenced("lease already held")
            return Lease(**row)

    def renew(self, lease: Lease, ttl_seconds: int) -> Lease:
        _uint(ttl_seconds, 86400, 1)
        with self._writer(lease) as db:
            row = db.execute("""
                UPDATE public.protection_lease SET expires_at=clock_timestamp()+%s*interval '1 second'
                WHERE singleton AND expires_at > clock_timestamp() RETURNING holder,generation,expires_at
                """, (ttl_seconds,)).fetchone()
            if not row:
                raise Fenced("lease expired")
            return Lease(**row)

    def revoke(self, lease: Lease) -> None:
        with self._connect() as db:
            db.execute("SET LOCAL synchronous_commit = on")
            self._lock(db)
            self._check(db, lease)
            db.execute("""UPDATE public.protection_lease SET holder=NULL,
                generation=generation+1, expires_at=clock_timestamp() WHERE singleton""")

    def create_intent(self, lease: Lease, intent: Intent) -> None:
        with self._writer(lease) as db:
            existing = db.execute("""SELECT intent_id,chain_id,wallet,token,router,role,amount_raw,approval,unwrap
                FROM public.protection_intent WHERE intent_id=%s""", (intent.intent_id,)).fetchone()
            if existing is not None:
                if existing != vars(intent):
                    raise Conflict("intent parameters changed")
                return
            added = db.execute("""INSERT INTO public.protection_intent
                (intent_id,chain_id,wallet,token,router,role,amount_raw,approval,unwrap,created_generation)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (intent.intent_id, intent.chain_id, intent.wallet, intent.token, intent.router,
                 intent.role.value, intent.amount_raw, intent.approval, intent.unwrap, lease.generation))
            if not added.rowcount:
                raise Conflict("position already has an unresolved trade")

    @staticmethod
    def _state(db, intent_id):
        intent = db.execute("SELECT * FROM public.protection_intent WHERE intent_id=%s",
                            (intent_id,)).fetchone()
        if intent is None:
            raise Conflict("unknown intent")
        rows = db.execute("""
            SELECT t.*, r.success, r.received_raw, (a.tx_id IS NOT NULL) AS accounted
            FROM public.protection_tx t LEFT JOIN public.protection_receipt r USING (tx_id)
            LEFT JOIN public.protection_accounting a USING (tx_id) WHERE t.intent_id=%s
            """, (intent_id,))
        return intent, {r["step"]: r for r in rows}

    def recovery(self, intent_id: str) -> Recovery:
        with self._connect() as db:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            return _next(*self._state(db, intent_id))

    def pending_intents(self) -> list[str]:
        with self._connect() as db:
            return [r["intent_id"] for r in db.execute("""SELECT intent_id FROM
                public.protection_intent WHERE completed_at IS NULL ORDER BY created_at,intent_id""")]

    @staticmethod
    def _authorize(intent, txs, request, policy, role):
        if (intent["role"] != role.value or (request.step is Step.BUY) != (role is Role.BUY)
                or (intent["chain_id"], intent["wallet"], intent["router"])
                != (policy.chain_id, policy.wallet, policy.router)
                or intent["token"] not in policy.tokens):
            raise Conflict("signer role, operation or configured route mismatch")
        limit = policy.max_buy_raw if role is Role.BUY else policy.max_sell_raw
        if intent["amount_raw"] > limit:
            raise Conflict("approved input exceeds configured amount limit")
        if request.step is Step.UNWRAP:
            swap = txs.get("swap")
            if not intent["unwrap"] or not swap or not swap["accounted"]:
                raise Conflict("no approved unwrap amount")
            amount = int(swap["received_raw"])
        else:
            amount = int(intent["amount_raw"])
        recipient = policy.router if request.step is Step.APPROVAL else policy.wallet
        if request.amount_raw != amount or request.recipient != recipient:
            raise Conflict("amount or recipient differs from approved plan")
        if any(tx["wrapped"] != policy.wrapped for tx in txs.values()):
            raise Conflict("wrapped asset differs from durable route")
        if request.step is Step.APPROVAL:
            return intent["token"]
        return policy.wrapped if request.step is Step.UNWRAP else policy.router

    def _prepare_mock(self, lease: Lease, request: SignRequest, policy: SignerPolicy,
                      role: Role) -> Prepared:
        _label(request.idempotency_key)
        with self._writer(lease) as db:
            intent, txs = self._state(db, request.intent_id)
            target = self._authorize(intent, txs, request, policy, role)
            previous = txs.get(request.step.value)
            if previous is not None:
                if previous["idempotency_key"] != request.idempotency_key:
                    raise Conflict("different request for a persisted step")
                return Prepared(previous["tx_id"], request, int(previous["amount_raw"]),
                                previous["prepared_generation"], previous["nonce"])
            if _next(intent, txs) != Recovery(Action.PREPARE, request.step):
                raise Conflict("not the next eligible step")
            chain_wallet = (intent["chain_id"], intent["wallet"])
            # Mock wallets start at zero. The same lock and namespace cover
            # BUY, SELL and every leg; the client cannot supply a nonce.
            wallet_state = db.execute("""SELECT max(nonce) AS highest,
                max(consumed_nonce_seen) AS observed, count(*) FILTER (WHERE r.tx_id IS NULL) AS unresolved
                FROM public.protection_tx t LEFT JOIN public.protection_receipt r USING (tx_id)
                WHERE t.chain_id=%s AND t.wallet=%s""", chain_wallet).fetchone()
            if wallet_state["unresolved"]:
                raise Conflict("earlier wallet transaction unresolved")
            highest = wallet_state["highest"]
            nonce = max(0 if highest is None else highest + 1, wallet_state["observed"] or 0)
            _uint(nonce, _BIGINT)
            amount = request.amount_raw
            identity = (request.intent_id, request.step.value, request.idempotency_key,
                        *chain_wallet, intent["token"], policy.wrapped, target, request.recipient,
                        policy.router, amount, nonce)
            tx_id = "mock:" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()
            inserted = db.execute("""INSERT INTO public.protection_tx
                (tx_id,intent_id,chain_id,wallet,step,idempotency_key,nonce,amount_raw,prepared_generation,
                 router,target,recipient,wrapped)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (tx_id, request.intent_id, *chain_wallet, request.step.value, request.idempotency_key,
                 nonce, amount, lease.generation, policy.router, target, request.recipient, policy.wrapped))
            if not inserted.rowcount:
                raise Conflict("idempotency key or nonce already reserved")
            return Prepared(tx_id, request, amount, lease.generation, nonce)

    def _acknowledge_mock(self, lease: Lease, tx_id: str, policy: SignerPolicy, role: Role) -> bool:
        with self._writer(lease) as db:
            tx = db.execute("""SELECT t.*,r.tx_id AS mined FROM public.protection_tx t
                LEFT JOIN public.protection_receipt r USING (tx_id) WHERE t.tx_id=%s""",
                (tx_id,)).fetchone()
            if not tx:
                raise Conflict("no durable pre-broadcast record")
            intent, txs = self._state(db, tx["intent_id"])
            request = SignRequest(tx["intent_id"], Step(tx["step"]), tx["idempotency_key"],
                                  int(tx["amount_raw"]), tx["recipient"])
            if self._authorize(intent, txs, request, policy, role) != tx["target"] or tx["router"] != policy.router:
                raise Conflict("persisted target or router mismatch")
            if tx["broadcast_at"] is not None:
                return False
            if (tx["prepared_generation"] != lease.generation or tx["mined"] is not None
                    or tx["consumed_nonce_seen"] is not None):
                raise Conflict("unacknowledged historical transaction: recover by hash only")
            db.execute("""UPDATE public.protection_tx SET broadcast_at=clock_timestamp(),
                broadcast_generation=%s WHERE tx_id=%s""", (lease.generation, tx_id))
            return True

    def observe_consumed_nonce(self, lease: Lease, tx_id: str, latest_nonce: int) -> None:
        """Missing receipt + higher mined nonce is NOT success. Keep reservation."""
        _uint(latest_nonce, _BIGINT)
        with self._writer(lease) as db:
            if not db.execute("""UPDATE public.protection_tx t
                SET consumed_nonce_seen=greatest(consumed_nonce_seen,%s)
                WHERE tx_id=%s AND nonce < %s AND NOT EXISTS
                (SELECT 1 FROM public.protection_receipt r WHERE r.tx_id=t.tx_id)""",
                (latest_nonce, tx_id, latest_nonce)).rowcount:
                raise Conflict("observation does not prove a consumed, unresolved nonce")

    def record_receipt(self, lease: Lease, receipt: Receipt) -> bool:
        with self._writer(lease) as db:
            tx = db.execute("SELECT * FROM public.protection_tx WHERE tx_id=%s",
                            (receipt.tx_id,)).fetchone()
            if not tx:
                raise Conflict("unknown transaction")
            existing = db.execute("""SELECT tx_id,block_hash,success,spent_raw,received_raw
                FROM public.protection_receipt WHERE tx_id=%s""", (receipt.tx_id,)).fetchone()
            if existing:
                if existing != vars(receipt):
                    raise Conflict("conflicting receipt; manual review required")
                return False
            if tx["step"] in ("swap", "buy_swap") and receipt.success:
                if not (0 < receipt.spent_raw <= tx["amount_raw"] and receipt.received_raw > 0):
                    raise Conflict("successful swap requires receipt-bound deltas")
            elif receipt.spent_raw or receipt.received_raw:
                raise Conflict("only successful swaps have trade deltas")
            db.execute("""INSERT INTO public.protection_receipt
                (tx_id,block_hash,success,spent_raw,received_raw,observed_generation)
                VALUES (%s,%s,%s,%s,%s,%s)""", (receipt.tx_id, receipt.block_hash, receipt.success,
                receipt.spent_raw, receipt.received_raw, lease.generation))
            if tx["step"] == "unwrap" and receipt.success:
                self._complete(db, tx["intent_id"])
            return True

    @staticmethod
    def _complete(db, intent_id):
        db.execute("""UPDATE public.protection_intent SET completed_at=clock_timestamp()
            WHERE intent_id=%s AND completed_at IS NULL""", (intent_id,))

    def account_swap(self, lease: Lease, intent_id: str) -> bool:
        with self._writer(lease) as db:
            intent, txs = self._state(db, intent_id)
            tx = txs.get("buy_swap" if intent["role"] == Role.BUY else "swap")
            if tx is None or tx["success"] is not True:
                raise Conflict("no confirmed successful swap")
            if tx["accounted"]:
                return False
            db.execute("""INSERT INTO public.protection_accounting
                (tx_id,intent_id,spent_raw,received_raw,booked_generation)
                SELECT tx_id,%s,spent_raw,received_raw,%s FROM public.protection_receipt
                WHERE tx_id=%s""", (intent_id, lease.generation, tx["tx_id"]))
            if not intent["unwrap"]:
                self._complete(db, intent_id)
            return True
