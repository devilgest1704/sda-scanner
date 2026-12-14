"""Staging rehearsal: V2 decision -> lot-bound journal intent -> confirmed lot mutation.

Not called by the read-only systemd service. No live signing implementation.
"""
import hashlib
from decimal import Decimal

import swing_sell_v2 as v2
from protection.journal import Conflict
from protection.reader import address


def plan(journal, lease, lot_id, mark, observed_at, wallet_raw, router, *, approval, unwrap):
    router = address(router)
    if not isinstance(mark, Decimal) or not mark.is_finite() or mark <= 0:
        raise ValueError("invalid mark")
    if observed_at.tzinfo is None or type(wallet_raw) is not int or wallet_raw < 0:
        raise ValueError("missing observation evidence")
    with journal._writer(lease) as db:
        lot = db.execute("SELECT * FROM public.protection_lot WHERE lot_id=%s FOR UPDATE", (lot_id,)).fetchone()
        if not lot:
            raise Conflict("unknown lot")
        chain_wallet_token = (lot["chain_id"], lot["wallet"], lot["token"])
        quantity = int(lot["remaining_raw"])
        cost = lot["basis_sda"]
        if lot["origin"] == "UNRESOLVED" or not cost or quantity <= 0:
            return {"action": "HOLD", "reason": "INVALID_POSITION_BASIS"}
        observed = db.execute("SELECT clock_timestamp() AS ts").fetchone()["ts"]
        if not 0 <= (observed-observed_at).total_seconds() <= 300:
            return {"action": "HOLD", "reason": "STALE_PRICE"}
        total = db.execute("SELECT sum(remaining_raw) AS qty FROM public.protection_lot "
                           "WHERE chain_id=%s AND wallet=%s AND token=%s", chain_wallet_token).fetchone()["qty"]
        if wallet_raw != total:
            return {"action": "HOLD", "reason": "WALLET_MISMATCH"}
        if db.execute("""SELECT 1 FROM public.protection_intent i
                LEFT JOIN public.protection_lot_decision d USING(intent_id)
                LEFT JOIN public.protection_lot_application a USING(intent_id)
                WHERE i.chain_id=%s AND i.wallet=%s AND i.token=%s
                AND (i.completed_at IS NULL OR (d.intent_id IS NOT NULL AND a.tx_id IS NULL))""",
                      chain_wallet_token).fetchone():
            return {"action": "HOLD", "reason": "PENDING_INTENT"}
        state = v2.update_trailing_peak({"profit_partial_done": lot["partial_done"],
            "trailing_armed": lot["trailing_armed"], "highest_price_since_trailing_activation": lot["peak"]}, mark)
        if lot["trailing_armed"]:
            db.execute("UPDATE public.protection_lot SET peak=%s,trail=%s WHERE lot_id=%s",
                       (state["highest_price_since_trailing_activation"], state["current_trailing_price"], lot_id))
        decision = v2.decide(state, mark / (cost / (Decimal(quantity) / 10**lot["decimals"])) - 1, mark)
        if decision["action"] == "HOLD":
            return decision
        amount = int(quantity * Decimal(decision.get("fraction", "1")))
        if not amount:
            return {"action": "HOLD", "reason": "ZERO_RAW_SELL"}
        intent = hashlib.sha256(f"{lot_id}:{lot['revision']}:{decision['reason']}".encode()).hexdigest()
        db.execute("""INSERT INTO public.protection_intent
            (intent_id,chain_id,wallet,token,router,amount_raw,role,approval,unwrap,created_generation)
            VALUES (%s,%s,%s,%s,%s,%s,'protection_sell',%s,%s,%s)""",
                   (intent, *chain_wallet_token, router, amount, approval, unwrap, lease.generation))
        db.execute("INSERT INTO public.protection_lot_decision VALUES (%s,%s,%s,%s,%s,%s)",
                   (intent, lot_id, lot["revision"], mark, decision["action"], decision["reason"]))
        return {**decision, "intent_id": intent, "amount_raw": amount}


def apply_confirmed(journal, lease, intent_id):
    """Project a verified swap movement once. Approval and unwrap cannot book another disposal."""
    with journal._writer(lease) as db:
        row = db.execute("""SELECT d.*,a.tx_id,a.spent_raw,a.received_raw,l.remaining_raw,
            l.basis_sda,l.revision AS current_revision FROM public.protection_lot_decision d
            JOIN public.protection_accounting a USING(intent_id)
            JOIN public.protection_lot l USING(lot_id) WHERE d.intent_id=%s FOR UPDATE OF l""",
                         (intent_id,)).fetchone()
        if not row:
            raise Conflict("no accounted swap bound to this lot")
        if db.execute("SELECT 1 FROM public.protection_lot_application WHERE tx_id=%s",
                      (row["tx_id"],)).fetchone():
            return False
        if row["current_revision"] != row["revision"] or not 0 < row["spent_raw"] <= row["remaining_raw"]:
            raise Conflict("lot changed since decision")
        proceeds = row["received_raw"] / Decimal(10**18)
        partial = row["action"] == "PARTIAL_SELL"
        allocated = row["basis_sda"] * row["spent_raw"] / row["remaining_raw"]
        if partial:
            updated = v2.apply_confirmed_partial(
                {"remaining_quantity": int(row["remaining_raw"]), "remaining_cost_basis": str(row["basis_sda"]),
                 "last_market_price": str(row["reference_price"])}, int(row["spent_raw"]), proceeds,
                db.execute("SELECT clock_timestamp() AS ts").fetchone()["ts"].isoformat())
            allocated = Decimal(updated["sold_cost_basis"])
            db.execute("UPDATE public.protection_lot SET partial_done=true,trailing_armed=true,peak=%s,trail=%s "
                       "WHERE lot_id=%s", (updated["highest_price_since_trailing_activation"],
                                           updated["current_trailing_price"], row["lot_id"]))
        db.execute("""UPDATE public.protection_lot SET remaining_raw=remaining_raw-%s,basis_sda=basis_sda-%s,
            realized_sda=realized_sda+%s,revision=revision+1 WHERE lot_id=%s""",
                   (row["spent_raw"], allocated, proceeds-allocated, row["lot_id"]))
        db.execute("INSERT INTO public.protection_lot_application VALUES (%s,%s,%s,%s)",
                   (row["tx_id"], intent_id, allocated, proceeds))
        return True
