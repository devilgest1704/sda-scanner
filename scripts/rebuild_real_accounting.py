#!/usr/bin/env python3
"""Read-only Sidra blockchain accounting reconstruction. No signing or trading."""
import os, sys, json, time, hashlib, requests
from pathlib import Path
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from decimal import Decimal
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import local, Lock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from real_trading_config import DUST_TOKEN_QUANTITY

BASE=os.getenv("SIDRA_EXPLORER_API","https://ledger.sidrachain.com/api/v2").rstrip("/")
RPC=os.getenv("SIDRA_RPC_URL","https://node.sidrachain.com")
WALLET=os.getenv("REAL_ACCOUNTING_WALLET","0x9e3643f2ac15c91ee83aa2814015f15b18d573f2").lower()
WSDA=os.getenv("SIDRA_WSDA_ADDRESS","0xE4095a910209D7BE03B55D02F40d4554B1666182").lower()
ROUTER=os.getenv("SIDRA_ROUTER_ADDRESS","0x35cAC72Db00e8dAC0e4f7F8A0F53D339E0cC23fb").lower()
CHAIN=97453
ZERO="0x"+"0"*40
# The wallet owner explicitly classified these currently held non-BOT assets
# as having no value on 2026-12-17. This exact contract allowlist is scoped to
# the current wallet snapshot; it never overrides balance/decimal integrity.
USER_CONFIRMED_ZERO_VALUE_WALLET="0x9e3643f2ac15c91ee83aa2814015f15b18d573f2"
USER_CONFIRMED_ZERO_VALUE_CHAIN=97453
USER_CONFIRMED_ZERO_VALUE_CONTRACTS=frozenset({
    "0x67618a56c3f2be4dcc0965c9fb76ee586892b7c1",  # zilostart.com
    "0xd9b072ede7c0118d813592fa29ba083165539168",  # DevSidraChain airdrop
    "0x9a2db33f8797a7fccd043019495487a66318cbad",  # JOINIT
    "0x1f2f1d5b91adfdd67c7b34b312d170d37e1797dd",  # NXS
    "0x93449d7504772c59c426297bb6bffe0de6803cc1",  # PI
    "0x4b306c1a642210b43cdd26ebcf549da7e2a4a7e2",  # ETH
    "0x686bf2c7df6cba57fbebdd6bd73b1cfae1c61787",  # ZEC
    "0xe120e3493adfe902b00d49eddc7993592c2b9fbc",  # SCT dust
})
OUT=Path("accounting_evidence"); OUT.mkdir(exist_ok=True)
THREAD_STATE=local(); REQ_LOCK=Lock(); REQ=0; RETRIES=0
EXPLORER_HTTP_MAX_ATTEMPTS=8
EXPLORER_MAX_RETRY_DELAY_SECONDS=180
LOG_FETCH_ATTEMPTS=3
# The explorer currently rate-limits concurrent detail/log reads. Keep those
# requests serialized; get() still applies bounded per-request exponential backoff.
EXPLORER_HTTP_WORKERS=1
TRANSFER_TOPIC="0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
CACHE_DIR=OUT / "verified_cache"
RESTORED_CACHE_DIR=OUT / "restored_cache"
CACHE_MAX_AGE=timedelta(days=90)


def reject_duplicate_wallet_holdings(holdings):
    """Fail closed if the explorer returns more than one row for a token contract."""
    seen=set()
    duplicates=set()
    for item in holdings:
        token=addr((item or {}).get("token") or {})
        if not token:
            raise RuntimeError("WALLET_TOKEN_CONTRACT_MISSING")
        if token in seen:
            duplicates.add(token)
        seen.add(token)
    if duplicates:
        raise RuntimeError("DUPLICATE_WALLET_TOKEN_HOLDING: "+",".join(sorted(duplicates)))
    return holdings


def verify_token_balance(contract, wallet, explorer_raw, explorer_decimals):
    """Verify explorer token metadata and balance against canonical RPC state."""
    contract = str(contract or "").lower()
    wallet = str(wallet or "").lower()
    if len(contract) != 42 or not contract.startswith("0x") or len(wallet) != 42:
        raise ValueError("invalid token or wallet address")
    decimals_result = rpc("eth_call", [{"to": contract, "data": "0x313ce567"}, "latest"])
    balance_data = "0x70a08231" + wallet[2:].rjust(64, "0")
    balance_result = rpc("eth_call", [{"to": contract, "data": balance_data}, "latest"])
    if not isinstance(decimals_result, str) or not decimals_result.startswith("0x"):
        raise ValueError("token decimals() returned invalid RPC data")
    if not isinstance(balance_result, str) or not balance_result.startswith("0x"):
        raise ValueError("token balanceOf() returned invalid RPC data")
    onchain_decimals = int(decimals_result, 16)
    onchain_balance = int(balance_result, 16)
    if onchain_decimals > 36:
        raise ValueError(f"unsupported on-chain token decimals: {onchain_decimals}")
    explorer_balance = int(str(explorer_raw))
    explorer_places = int(explorer_decimals)
    return {
        "onchain_decimals": onchain_decimals,
        "onchain_balance_raw": str(onchain_balance),
        "explorer_balance_raw": str(explorer_balance),
        "decimals_verified": onchain_decimals == explorer_places,
        "balance_verified": onchain_balance == explorer_balance,
        "integrity_error": (
            "TOKEN_DECIMALS_MISMATCH" if onchain_decimals != explorer_places else
            "TOKEN_BALANCE_MISMATCH" if onchain_balance != explorer_balance else None
        ),
    }


def active_open_contracts_from_lots(open_lots):
    """Contracts with a meaningful blockchain open lot, used for ledger reconciliation."""
    return {str(x["contract"]).lower() for x in open_lots
            if Decimal(str(x["quantity"]))>DUST_TOKEN_QUANTITY}


def open_lot_ledger_diagnostics(ledger_contracts, open_lots):
    ledger_contracts={str(x).lower() for x in ledger_contracts}
    active_open_contracts=active_open_contracts_from_lots(open_lots)
    return {
        "ledger_positions_without_meaningful_open_lot":sorted(ledger_contracts-active_open_contracts),
        "blockchain_open_lots_missing_from_ledger":sorted(active_open_contracts-ledger_contracts),
    }


def bot_open_contracts_from_lots(open_lots, bot_buy_contracts):
    """Return only meaningful open contracts with confirmed BOT-owned BUY evidence."""
    confirmed={str(x).lower() for x in bot_buy_contracts}
    return {str(x["contract"]).lower() for x in open_lots
            if str(x.get("contract") or "").lower() in confirmed
            and Decimal(str(x.get("quantity") or "0"))>DUST_TOKEN_QUANTITY}


def bot_owned_quantities_from_open_lots(open_lots, bot_buy_contracts):
    """Aggregate only confirmed BOT-owned FIFO lot quantities by token contract."""
    confirmed={str(x).lower() for x in bot_buy_contracts}
    quantities=defaultdict(Decimal)
    for lot in open_lots:
        contract=str(lot.get("contract") or "").lower()
        quantity=Decimal(str(lot.get("quantity") or "0"))
        if contract in confirmed and quantity>DUST_TOKEN_QUANTITY:
            quantities[contract]+=quantity
    return dict(quantities)


def verify_bot_wallet_balances(holdmap, bot_open_positions, bot_active_contracts):
    """Verify every BOT-owned open quantity without conflating external wallet assets."""
    required_by_contract=defaultdict(Decimal)
    for position in bot_open_positions:
        contract=str(position.get("token") or "").lower()
        quantity=Decimal(str(position.get("quantity") or "0"))
        if contract in bot_active_contracts:
            required_by_contract[contract]+=quantity
    for contract in bot_active_contracts:
        holding=holdmap.get(contract)
        if not isinstance(holding,dict):
            return False
        if holding.get("balance_verified") is not True or holding.get("decimals_verified") is not True:
            return False
        try:
            actual=Decimal(str(holding.get("quantity") or "0"))
        except Exception:
            return False
        if actual < required_by_contract.get(contract,Decimal(0)):
            return False
    return True


def is_user_confirmed_zero_value(holding):
    """Only trust the user's exact, integrity-verified zero-value contract list."""
    contract=str(holding.get("contract") or "").lower()
    return (CHAIN==USER_CONFIRMED_ZERO_VALUE_CHAIN
            and WALLET.lower()==USER_CONFIRMED_ZERO_VALUE_WALLET
            and contract in USER_CONFIRMED_ZERO_VALUE_CONTRACTS
            and holding.get("balance_verified") is True
            and holding.get("decimals_verified") is True)


def wallet_asset_valuations(priced, open_contracts, ledger_contracts, wsda, retrieved_at, bot_quantities_by_contract=None, bot_cost_basis_by_contract=None):
    """Keep executable SELL valuation and indicative spot marks as separate measures."""
    assets=[]
    bot_quantities={str(k).lower():Decimal(str(v)) for k,v in (bot_quantities_by_contract or {}).items()}
    bot_costs={str(k).lower():Decimal(str(v)) for k,v in (bot_cost_basis_by_contract or {}).items()}
    open_contracts={str(x).lower() for x in open_contracts}
    ledger_contracts={str(x).lower() for x in ledger_contracts}
    for holding in priced:
        contract=str(holding.get("contract") or "").lower()
        quantity=Decimal(str(holding.get("quantity") or "0"))
        if contract==wsda:
            bot_quantity=None; non_bot_quantity=None; category="WSDA"
        else:
            requested_bot_quantity=bot_quantities.get(contract,quantity if contract in open_contracts else Decimal(0))
            bot_quantity=min(quantity,max(Decimal(0),requested_bot_quantity))
            non_bot_quantity=max(Decimal(0),quantity-bot_quantity)
            if quantity<=DUST_TOKEN_QUANTITY: category="DUST"
            elif bot_quantity>DUST_TOKEN_QUANTITY and non_bot_quantity>DUST_TOKEN_QUANTITY: category="MIXED"
            elif bot_quantity>DUST_TOKEN_QUANTITY: category="BOT"
            elif contract in ledger_contracts: category="MANUAL"
            else: category="EXTERNAL"
        balance_verified=holding.get("balance_verified") is True
        decimals_verified=holding.get("decimals_verified") is True
        integrity_verified=balance_verified and decimals_verified
        spot_value=None; spot_price=None; spot_timestamp=None
        if integrity_verified and contract==wsda:
            spot_value=quantity; spot_price=Decimal(1); spot_timestamp=retrieved_at
        elif integrity_verified and holding.get("spot_value_sda") is not None:
            spot_value=Decimal(str(holding["spot_value_sda"]))
            raw_price=holding.get("spot_price_sda")
            spot_price=Decimal(str(raw_price)) if raw_price is not None else (spot_value/quantity if quantity>0 else None)
            spot_timestamp=holding.get("spot_quote_timestamp") or retrieved_at
        if integrity_verified and contract==wsda:
            status="VERIFIED"; value=quantity; price=Decimal(1); failure=None
            source="WSDA 1:1 SDA cash-equivalent"; sell_timestamp=retrieved_at
        elif (integrity_verified and is_user_confirmed_zero_value(holding)
              and category in {"EXTERNAL","DUST"}):
            status="ZERO_VALUE_USER_CLASSIFIED"; value=Decimal(0); price=None
            failure=None; source="USER_CONFIRMED_ZERO_VALUE_CLASSIFICATION"; sell_timestamp=retrieved_at
            spot_value=Decimal(0)
        elif integrity_verified and holding.get("exit_quote_sda") is not None:
            status="VERIFIED"; value=Decimal(str(holding["exit_quote_sda"]))
            price=value/quantity if quantity>0 else None; failure=None
            source="PinetSwap full-balance SELL-side eth_call"
            sell_timestamp=holding.get("exit_quote_timestamp") or retrieved_at
        else:
            status="UNAVAILABLE" if integrity_verified else "UNVERIFIED"
            value=None; price=None
            failure=(holding.get("integrity_error") or holding.get("exit_quote_error")
                     or "no verified full-balance SELL quote")
            source=None; sell_timestamp=None
        if contract==wsda and integrity_verified:
            executable_sell_value=quantity
        elif integrity_verified and holding.get("exit_quote_sda") is not None:
            executable_sell_value=Decimal(str(holding["exit_quote_sda"]))
        else:
            executable_sell_value=None
        executable_sell_status=("VERIFIED" if executable_sell_value is not None
            else ("UNAVAILABLE" if integrity_verified else "UNVERIFIED"))
        executable_sell_error=(None if executable_sell_value is not None else
            (holding.get("integrity_error") or holding.get("exit_quote_error")
             or "no verified full-balance SELL quote"))
        sell_price=(executable_sell_value/quantity
                    if executable_sell_value is not None and quantity>0 else None)
        assets.append({
            "token":holding.get("symbol") or contract[:10],"contract":contract,
            "quantity":str(quantity),"decimals":int(holding.get("decimals") or 0),
            "onchain_decimals":holding.get("onchain_decimals"),
            "onchain_balance_raw":holding.get("onchain_balance_raw"),
            "explorer_balance_raw":holding.get("explorer_balance_raw"),
            "balance_verified":balance_verified,"decimals_verified":decimals_verified,
            "category":category,"valuation_status":status,
            "price_sda":str(price) if price is not None else None,
            "price_timestamp":sell_timestamp if status=="VERIFIED" else None,
            "price_source":source,
            "user_zero_value_classified":status=="ZERO_VALUE_USER_CLASSIFIED",
            "classification_note":"User confirmed no value on 2026-12-17" if status=="ZERO_VALUE_USER_CLASSIFIED" else None,
            "spot_mark_price_sda":str(spot_price) if spot_price is not None else None,
            "spot_mark_timestamp":spot_timestamp,
            "spot_mark_value_sda":str(spot_value) if spot_value is not None else None,
            "spot_mark_source":("WSDA 1:1 SDA cash-equivalent" if contract==wsda and spot_value is not None
                else "PinetSwap 1 SDA BUY-side reference eth_call" if spot_value is not None else None),
            "spot_mark_failure_reason":None if spot_value is not None else (
                holding.get("integrity_error") or holding.get("buy_quote_error") or "no fresh verified 1 SDA spot mark"),
            "executable_sell_value_sda":str(executable_sell_value) if executable_sell_value is not None else None,
            "executable_sell_price_sda":str(sell_price) if sell_price is not None else None,
            "executable_sell_quote_timestamp":sell_timestamp,
            "executable_sell_quote_status":executable_sell_status,
            "executable_sell_quote_method":"FULL_BALANCE_SELL_QUOTE" if contract!=wsda and executable_sell_value is not None else ("WSDA_PARITY" if contract==wsda else None),
            "executable_sell_quote_error":executable_sell_error,
            "fee_tier":holding.get("exit_quote_fee"),
            "value_sda":str(value) if value is not None else None,
            "bot_owned_quantity":str(bot_quantity) if bot_quantity is not None else None,
            "non_bot_quantity":str(non_bot_quantity) if non_bot_quantity is not None else None,
            "non_bot_category":("MANUAL" if contract in ledger_contracts else "EXTERNAL")
                if non_bot_quantity is not None and non_bot_quantity>DUST_TOKEN_QUANTITY else None,
            "bot_owned_value_sda":str(value*bot_quantity/quantity) if value is not None and bot_quantity is not None and quantity>0 else None,
            "non_bot_value_sda":str(value*(non_bot_quantity/quantity)) if value is not None and non_bot_quantity is not None and quantity>0 else None,
            "bot_owned_spot_mark_value_sda":str(spot_value*bot_quantity/quantity)
                if spot_value is not None and bot_quantity is not None and quantity>0 else None,
            "non_bot_spot_mark_value_sda":str(spot_value*(non_bot_quantity/quantity))
                if spot_value is not None and non_bot_quantity is not None and quantity>0 else None,
            "bot_owned_executable_sell_value_sda":str(executable_sell_value*bot_quantity/quantity)
                if executable_sell_value is not None and bot_quantity is not None and quantity>0 else None,
            "non_bot_executable_sell_value_sda":str(executable_sell_value*(non_bot_quantity/quantity))
                if executable_sell_value is not None and non_bot_quantity is not None and quantity>0 else None,
            "bot_cost_basis_sda":str(bot_costs[contract]) if contract in bot_costs else None,
            "non_bot_cost_basis_sda":None,
            "value_method":("USER_CONFIRMED_ZERO_VALUE" if status=="ZERO_VALUE_USER_CLASSIFIED"
                else "FULL_BALANCE_SELL_QUOTE" if value is not None and contract!=wsda
                else "WSDA_PARITY" if value is not None else None),
            "failure_reason":failure,
        })
    return assets

class LogEvidenceError(RuntimeError):
    pass


def fetch_router_logs(transaction_hash):
    global RETRIES
    items = []
    params = {}
    seen = set()
    while True:
        for attempt in range(LOG_FETCH_ATTEMPTS):
            try:
                page = get(f"/transactions/{transaction_hash}/logs", params)
            except requests.RequestException as exc:
                raise LogEvidenceError(f"LOG_FETCH_FAILED: {transaction_hash}: {exc}") from exc
            if (isinstance(page, dict) and isinstance(page.get("items"), list)
                    and "next_page_params" in page
                    and all(isinstance(item, dict) for item in page["items"])):
                break
            if attempt + 1 < LOG_FETCH_ATTEMPTS:
                with REQ_LOCK: RETRIES += 1
                print(f"ACCOUNTING_RETRY log_page attempt={attempt + 1}", flush=True)
                time.sleep(2**attempt)
        else:
            code = "LOG_FETCH_INCOMPLETE" if items or params or page is not None else "LOG_FETCH_NULL"
            raise LogEvidenceError(f"{code}: invalid explorer log page for {transaction_hash}")
        items.extend(page["items"])
        next_page = page.get("next_page_params")
        if next_page is None:
            return {"items": items, "next_page_params": None}
        if not isinstance(next_page, dict) or not next_page:
            raise LogEvidenceError(f"LOG_FETCH_INCOMPLETE: invalid cursor for {transaction_hash}")
        cursor = json.dumps(next_page, sort_keys=True)
        if cursor in seen:
            raise LogEvidenceError(f"LOG_FETCH_INCOMPLETE: repeated cursor for {transaction_hash}")
        seen.add(cursor)
        params = next_page


def _log_fingerprint(log, explorer=False):
    if not isinstance(log, dict):
        raise LogEvidenceError("LOG_FETCH_INCOMPLETE: invalid log")
    address = addr(log.get("address"))
    data = log.get("data")
    topics = log.get("topics")
    if (not address.startswith("0x") or len(address) != 42
            or not isinstance(data, str) or not data.startswith("0x")
            or not isinstance(topics, list)):
        raise LogEvidenceError("LOG_FETCH_INCOMPLETE: missing log fields")
    if explorer:
        topics = list(topics)
        while topics and topics[-1] is None:
            topics.pop()
    if any(not isinstance(topic, str) or len(topic) != 66 or not topic.startswith("0x")
           for topic in topics):
        raise LogEvidenceError("LOG_FETCH_INCOMPLETE: invalid log topics")
    try:
        int(address[2:], 16)
        if len(data) % 2:
            raise ValueError("odd data length")
        bytes.fromhex(data[2:])
        for topic in topics:
            bytes.fromhex(topic[2:])
    except ValueError as exc:
        raise LogEvidenceError("LOG_FETCH_INCOMPLETE: invalid hexadecimal log") from exc
    return address.lower(), data.lower(), tuple(topic.lower() for topic in topics)


def _log_index(log, explorer=False):
    key = "index" if explorer else "logIndex"
    value = log.get(key)
    if value is None:
        raise LogEvidenceError("LOG_FETCH_INCOMPLETE: canonical log index missing")
    try:
        if isinstance(value, str):
            return int(value, 16) if value.lower().startswith("0x") else int(value)
        return int(value)
    except (TypeError, ValueError) as exc:
        raise LogEvidenceError("LOG_FETCH_INCOMPLETE: invalid canonical log index") from exc


def verify_transaction_evidence(transaction_hash, receipt, block, explorer_logs):
    """Compare explorer events with a receipt and its current canonical block."""
    if not isinstance(receipt, dict) or not isinstance(block, dict):
        raise LogEvidenceError("LOG_FETCH_INCOMPLETE: receipt or canonical block unavailable")
    if str(receipt.get("transactionHash") or "").lower() != transaction_hash.lower():
        raise LogEvidenceError("RECEIPT_MISMATCH: transaction hash differs from requested transaction")
    block_hash = str(receipt.get("blockHash") or "").lower()
    if not block_hash or not isinstance(receipt.get("blockNumber"), str):
        raise LogEvidenceError("LOG_FETCH_INCOMPLETE: receipt block identity unavailable")
    if (str(block.get("hash") or "").lower() != block_hash
            or str(block.get("number") or "").lower() != str(receipt.get("blockNumber") or "").lower()):
        raise LogEvidenceError("REORG_DETECTED: noncanonical block does not match receipt block hash or number")
    if (receipt.get("status") not in ("0x0", "0x1")
            or not isinstance(receipt.get("logs"), list)
            or not isinstance(explorer_logs, list)):
        raise LogEvidenceError("LOG_FETCH_INCOMPLETE: invalid receipt status or log collection")
    try:
        block_number=int(receipt["blockNumber"],16)
        gas_used=int(receipt["gasUsed"],16)
        gas_price=int(receipt["effectiveGasPrice"],16)
        if block_number < 0 or gas_used < 0 or gas_price < 0:
            raise ValueError("negative receipt quantity")
    except (KeyError,TypeError,ValueError) as exc:
        raise LogEvidenceError("LOG_FETCH_INCOMPLETE: missing or invalid receipt gas or block") from exc
    receipt_fingerprints = []
    receipt_indices = []
    for log in receipt["logs"]:
        if not isinstance(log, dict):
            raise LogEvidenceError("LOG_FETCH_INCOMPLETE: invalid receipt log")
        if str(log.get("blockHash") or "").lower() != block_hash:
            raise LogEvidenceError("BLOCK_HASH_MISMATCH: receipt log block hash differs from receipt")
        if str(log.get("transactionHash") or "").lower() != transaction_hash.lower():
            raise LogEvidenceError("RECEIPT_MISMATCH: receipt log transaction hash differs")
        if log.get("removed") is not False:
            raise LogEvidenceError("REORG_DETECTED: receipt contains a removed log")
        receipt_fingerprints.append(_log_fingerprint(log))
        receipt_indices.append(_log_index(log))
    explorer_fingerprints = []
    explorer_indices = []
    verified_logs = []
    for log in explorer_logs:
        if not isinstance(log, dict):
            raise LogEvidenceError("LOG_FETCH_INCOMPLETE: invalid explorer log")
        if str(log.get("block_hash") or "").lower() != block_hash:
            raise LogEvidenceError("BLOCK_HASH_MISMATCH: explorer log block hash differs from canonical receipt")
        if str(log.get("transaction_hash") or "").lower() != transaction_hash.lower():
            raise LogEvidenceError("RECEIPT_MISMATCH: explorer log transaction hash differs from receipt")
        if log.get("block_number") != block_number:
            raise LogEvidenceError("BLOCK_HASH_MISMATCH: explorer log block number differs from receipt")
        fingerprint = _log_fingerprint(log, explorer=True)
        explorer_fingerprints.append(fingerprint)
        explorer_indices.append(_log_index(log, explorer=True))
        # WSDA transfers used for accounting are decoded from verified raw data,
        # not from the explorer's optional decoded representation.
        address, data, topics = fingerprint
        verified = dict(log)
        if address == WSDA and topics and topics[0] == TRANSFER_TOPIC:
            if len(topics) != 3 or len(data) != 66:
                raise LogEvidenceError("LOG_FETCH_INCOMPLETE: invalid WSDA transfer")
            verified["decoded"] = {"parameters": [
                {"name": "from", "value": "0x" + topics[1][-40:]},
                {"name": "to", "value": "0x" + topics[2][-40:]},
                {"name": "value", "value": str(int(data, 16))},
            ]}
        verified_logs.append(verified)
    if sorted(receipt_indices) != sorted(explorer_indices):
        raise LogEvidenceError("RECEIPT_MISMATCH: explorer log indices do not match receipt")
    if sorted(receipt_fingerprints) != sorted(explorer_fingerprints):
        raise LogEvidenceError("RECEIPT_MISMATCH: explorer logs do not match receipt (canonical receipt differs)")
    return verified_logs

def wsda_transfer_flows(logs):
    flows=[]
    for log in logs:
        address,data,topics=_log_fingerprint(log,explorer=True)
        if address==WSDA and topics and topics[0]==TRANSFER_TOPIC:
            if len(topics)!=3 or len(data)!=66:
                raise LogEvidenceError("LOG_FETCH_INCOMPLETE: invalid WSDA transfer")
            flows.append(("0x"+topics[1][-40:],"0x"+topics[2][-40:],
                          Decimal(int(data,16))/Decimal(10**18)))
    return flows


def verified_router_logs(transaction_hash, expected_success=None, expected_fee_raw=None):
    """Revalidate cached evidence against the current canonical chain before use."""
    transaction_hash = transaction_hash.lower()
    if len(transaction_hash) != 66 or not transaction_hash.startswith("0x"):
        raise LogEvidenceError("LOG_FETCH_INCOMPLETE: invalid transaction hash")
    try:
        bytes.fromhex(transaction_hash[2:])
    except ValueError as exc:
        raise LogEvidenceError("LOG_FETCH_INCOMPLETE: invalid transaction hash") from exc
    receipt = rpc("eth_getTransactionReceipt", [transaction_hash])
    if not isinstance(receipt, dict) or not receipt.get("blockNumber"):
        raise LogEvidenceError("LOG_FETCH_INCOMPLETE: transaction receipt unavailable")
    if expected_success is not None and receipt.get("status") != ("0x1" if expected_success else "0x0"):
        raise LogEvidenceError("LOG_FETCH_INCOMPLETE: receipt and explorer status disagree")
    if expected_fee_raw is not None:
        try:
            receipt_fee=int(receipt["gasUsed"],16)*int(receipt["effectiveGasPrice"],16)
            if int(expected_fee_raw) != receipt_fee:
                raise ValueError("fee mismatch")
        except (KeyError,TypeError,ValueError) as exc:
            raise LogEvidenceError("LOG_FETCH_INCOMPLETE: receipt and explorer gas disagree") from exc
    block = rpc("eth_getBlockByNumber", [receipt["blockNumber"], False])
    block_hash = str(receipt.get("blockHash") or "").lower()
    if len(block_hash) != 66 or not block_hash.startswith("0x"):
        raise LogEvidenceError("LOG_FETCH_INCOMPLETE: invalid receipt block hash")
    try:
        bytes.fromhex(block_hash[2:])
    except ValueError as exc:
        raise LogEvidenceError("LOG_FETCH_INCOMPLETE: invalid receipt block hash") from exc
    key = Path(str(CHAIN)) / transaction_hash / (block_hash + ".json")
    restored_path = RESTORED_CACHE_DIR / key
    path = CACHE_DIR / key
    now = datetime.now(timezone.utc)
    verified_at = now
    logs = None
    if restored_path.exists():
        try:
            cached = json.loads(restored_path.read_text(encoding="utf-8"))
            verified_at = datetime.fromisoformat(cached["verified_at"])
            if (cached.get("chain_id") != CHAIN or cached.get("transaction_hash") != transaction_hash
                    or cached.get("block_hash") != block_hash
                    or cached.get("evidence_status") not in {"VERIFIED", "VALID_EMPTY_LOGS"}
                    or verified_at.tzinfo is None or not timedelta(0) <= now - verified_at <= CACHE_MAX_AGE):
                raise ValueError("invalid or expired evidence metadata")
            logs = verify_transaction_evidence(transaction_hash, receipt, block, cached["explorer_logs"])
        except (OSError, ValueError, TypeError, KeyError, LogEvidenceError) as exc:
            print(f"Discarding invalid cached evidence for {transaction_hash}: {exc}", flush=True)
            verified_at = now
    if logs is None:
        page = fetch_router_logs(transaction_hash)
        logs = verify_transaction_evidence(transaction_hash, receipt, block, page["items"])
    transfers=[]
    for log in logs:
        address, data, topics = _log_fingerprint(log, explorer=True)
        if len(topics)==3 and topics[0]==TRANSFER_TOPIC and len(data)==66:
            transfers.append({"token":address, "from":"0x"+topics[1][-40:],
                "to":"0x"+topics[2][-40:], "quantity_raw":str(int(data,16))})
    wsda_flows=wsda_transfer_flows(logs)
    cache = {"chain_id": CHAIN, "transaction_hash": transaction_hash, "block_hash": block_hash,
             "block_number": receipt["blockNumber"], "receipt_status": receipt["status"],
             "gas_used": receipt.get("gasUsed"), "effective_gas_price": receipt.get("effectiveGasPrice"),
             "gas_sda":str(Decimal(int(receipt["gasUsed"],16)*int(receipt["effectiveGasPrice"],16))/Decimal(10**18)),
             "token_transfers": transfers,
             "wsda_proceeds_sda": str(wsda_sell_proceeds(wsda_flows,WALLET,ROUTER,ZERO)),
             "evidence_status": "VALID_EMPTY_LOGS" if not logs else "VERIFIED",
             "receipt": receipt, "explorer_logs": logs, "source": "canonical RPC receipt + explorer",
             "verified_at": verified_at.isoformat()}
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(cache, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)
    return {"items": logs, "next_page_params": None,
            "evidence_status": cache["evidence_status"]}

def _retry_delay(response, attempt):
    """Bound transient HTTP backoff and honor either form of Retry-After."""
    fallback = min(EXPLORER_MAX_RETRY_DELAY_SECONDS, 5 * (2 ** attempt))
    requested = 0.0
    raw = response.headers.get("Retry-After") if response is not None else None
    if raw:
        try:
            requested = max(0.0, float(raw))
        except (TypeError, ValueError):
            try:
                retry_at = parsedate_to_datetime(raw)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                requested = max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                requested = 0.0
    return min(EXPLORER_MAX_RETRY_DELAY_SECONDS, max(fallback, requested))


def get(path,params=None):
    global REQ, RETRIES
    if not hasattr(THREAD_STATE,"session"):
        session=requests.Session()
        session.headers.update({"User-Agent":"sda-real-accounting-readonly/2.0","Accept":"application/json"})
        THREAD_STATE.session=session
    retryable_statuses = {429, 500, 502, 503, 520, 521, 522, 523, 524}
    for n in range(EXPLORER_HTTP_MAX_ATTEMPTS):
        response = None
        delay = min(EXPLORER_MAX_RETRY_DELAY_SECONDS, 2 ** n)
        try:
            response=THREAD_STATE.session.get(BASE+path,params=params,timeout=(15,90))
            with REQ_LOCK: REQ+=1
            if response.status_code not in retryable_statuses:
                response.raise_for_status()
                return response.json()
            if n == EXPLORER_HTTP_MAX_ATTEMPTS - 1:
                response.raise_for_status()
            with REQ_LOCK: RETRIES += 1
            print(f"ACCOUNTING_RETRY explorer_http status={response.status_code} attempt={n + 1} retry_after={response.headers.get('Retry-After') or 'none'}", flush=True)
            delay = _retry_delay(response, n)
        except (requests.Timeout, requests.ConnectionError, requests.exceptions.JSONDecodeError) as exc:
            if n == EXPLORER_HTTP_MAX_ATTEMPTS - 1:
                raise
            with REQ_LOCK: RETRIES += 1
            print(f"ACCOUNTING_RETRY explorer_exception type={type(exc).__name__} attempt={n + 1}", flush=True)
        time.sleep(delay)

def paged(path,params=None):
    global RETRIES
    p=dict(params or {}); rows=[]; pages=0; seen=set()
    while True:
        d=None; last_shape="unknown"
        for attempt in range(5):
            d=get(path,p)
            if (isinstance(d,dict) and isinstance(d.get("items"),list)
                    and all(isinstance(item,dict) for item in d["items"])
                    and "next_page_params" in d
                    and (d["next_page_params"] is None
                         or isinstance(d["next_page_params"],dict) and d["next_page_params"])):
                break
            if isinstance(d,dict):
                last_shape=f"object keys={sorted(str(k) for k in d.keys())}"
            else:
                last_shape=f"type={type(d).__name__}"
            if attempt<4:
                with REQ_LOCK: RETRIES += 1
                print(f"ACCOUNTING_RETRY malformed_page attempt={attempt + 1}",flush=True)
                time.sleep(min(2**attempt,16))
        if (not isinstance(d,dict) or not isinstance(d.get("items"),list)
                or not all(isinstance(item,dict) for item in d["items"])
                or "next_page_params" not in d
                or (d["next_page_params"] is not None
                    and (not isinstance(d["next_page_params"],dict) or not d["next_page_params"]))):
            raise RuntimeError(f"Unexpected paginated response: {path} ({last_shape})")
        rows.extend(d["items"]); pages+=1
        nxt=d.get("next_page_params")
        if nxt is None: return rows,pages
        k=json.dumps(nxt,sort_keys=True)
        if k in seen: raise RuntimeError("Pagination cursor loop: "+path)
        seen.add(k); p=dict(nxt)
        if pages>100000: raise RuntimeError("Pagination cap: "+path)


def fetch_transaction_detail(transaction_hash):
    try:
        for attempt in range(LOG_FETCH_ATTEMPTS):
            payload=get(f"/transactions/{transaction_hash}")
            if (isinstance(payload,dict)
                    and str(payload.get("hash") or "").lower()==transaction_hash.lower()):
                return transaction_hash,payload,None
            if attempt+1<LOG_FETCH_ATTEMPTS:
                time.sleep(2**attempt)
        return transaction_hash,{},"transaction detail response missing, invalid, or mismatched"
    except Exception as exc:
        return transaction_hash,{},str(exc)


def rpc(method,params):
    global RETRIES
    retryable_statuses = {429, 500, 502, 503, 520, 521, 522, 523, 524}
    for attempt in range(EXPLORER_HTTP_MAX_ATTEMPTS):
        response = None
        delay = min(EXPLORER_MAX_RETRY_DELAY_SECONDS, 2 ** attempt)
        try:
            response=requests.post(RPC,json={"jsonrpc":"2.0","id":1,"method":method,"params":params},
                timeout=(10,30),headers={"Content-Type":"application/json","User-Agent":"sda-accounting-readonly/2.0"})
            if response.status_code not in retryable_statuses:
                response.raise_for_status()
                d=response.json()
                if d is not None:
                    if not isinstance(d,dict):
                        raise RuntimeError(f"RPC {method} returned an invalid response")
                    if d.get("error"): raise RuntimeError(str(d["error"]))
                    result=d.get("result")
                    if result is not None or method not in {"eth_getTransactionReceipt", "eth_getBlockByNumber"}:
                        return result
            elif attempt == EXPLORER_HTTP_MAX_ATTEMPTS - 1:
                response.raise_for_status()
            else:
                with REQ_LOCK: RETRIES += 1
                print(f"ACCOUNTING_RETRY rpc_http method={method} status={response.status_code} attempt={attempt + 1}", flush=True)
                delay = _retry_delay(response, attempt)
        except (requests.Timeout, requests.ConnectionError, requests.exceptions.JSONDecodeError) as exc:
            if attempt == EXPLORER_HTTP_MAX_ATTEMPTS - 1:
                raise
            with REQ_LOCK: RETRIES += 1
            print(f"ACCOUNTING_RETRY rpc_exception method={method} type={type(exc).__name__} attempt={attempt + 1}", flush=True)
        if attempt < EXPLORER_HTTP_MAX_ATTEMPTS - 1:
            time.sleep(delay)
    raise RuntimeError(f"RPC {method} returned null after bounded retries")

def addr(x):
    if isinstance(x,dict): return str(x.get("hash") or x.get("address_hash") or "").lower()
    return str(x or "").lower()

def dec(raw,places):
    return Decimal(str(raw or "0"))/(Decimal(10)**int(places or 0))

def rawval(v):
    if isinstance(v,dict): return v.get("value",v.get("raw",0))
    return v or 0

def dump(name,obj):
    p=OUT/name; p.write_text(json.dumps(obj,indent=2,sort_keys=True,default=str)+"\n",encoding="utf-8")
    return hashlib.sha256(p.read_bytes()).hexdigest()

def native_cash_expected(opening_balance, opening_wsda, native_in, native_out,
                         router_buy_spend, wsda_external_in, wsda_external_out,
                         wsda_router_spend, sell_proceeds, residual_wsda, wallet_fees):
    """Expected native balance, accounting for the wallet's SDA/WSDA cash-equivalent."""
    return (opening_balance + opening_wsda + native_in - native_out - router_buy_spend
            + wsda_external_in - wsda_external_out - wsda_router_spend
            + sell_proceeds - residual_wsda - wallet_fees)


def native_balance_index_state(indexed_raw, latest_raw, explorer_raw):
    """Compare RPC balances at the explorer's indexed block and at latest."""
    indexed_raw = int(indexed_raw)
    latest_raw = int(latest_raw)
    explorer_text = str(explorer_raw or "").strip()
    if not explorer_text:
        explorer_value = None
    elif explorer_text.lower().startswith("0x"):
        explorer_value = int(explorer_text, 16)
    else:
        explorer_value = int(explorer_text)
    indexed_sda = Decimal(indexed_raw) / Decimal(10**18)
    latest_sda = Decimal(latest_raw) / Decimal(10**18)
    index_lag_sda = latest_sda - indexed_sda
    return {
        "indexed_balance_sda": indexed_sda,
        "latest_balance_sda": latest_sda,
        "index_lag_sda": index_lag_sda,
        "index_lag_detected": abs(index_lag_sda) > Decimal("0.00000001"),
        "explorer_balance_matches": explorer_value is not None and explorer_value == indexed_raw,
    }

def consume_fifo_lots(queue, quantity):
    """Consume a quantity from FIFO lots and return (matches, unmatched_quantity)."""
    remaining=Decimal(str(quantity)); matches=[]
    while remaining>Decimal("1e-18") and queue:
        lot=queue[0]; take=min(remaining,lot["remaining"])
        ratio=take/lot["qty"]
        matches.append({"lot":lot,"qty":take,"cost":lot["cost"]*ratio,
                        "gas":lot["buy_gas"]*ratio})
        lot["remaining"]-=take; remaining-=take
        if lot["remaining"]<=Decimal("1e-18"): queue.popleft()
    return matches,remaining



def router_buy_calldata_matches(detail, tx, token_contract, native_value, wallet, wsda):
    """Verify an exactInputSingle WSDA->token BUY from calldata when explorer logs are absent."""
    candidates=[]
    raw=str((detail or {}).get("raw_input") or (tx or {}).get("raw_input") or "")
    if raw: candidates.append(raw)
    decoded=(detail or {}).get("decoded_input") or {}
    for parameter in decoded.get("parameters",[]) if isinstance(decoded,dict) else []:
        value=parameter.get("value") if isinstance(parameter,dict) else None
        if not isinstance(value,list): continue
        if len(value)>=8 and all(isinstance(x,(str,int)) for x in value[:8]):
            candidates.append(value)
        candidates.extend(x for x in value if isinstance(x,str) and x.lower().startswith("0x414bf389"))

    expected_native=Decimal(str(native_value))*Decimal(10**18)
    wallet=str(wallet or "").lower()
    wsda=str(wsda or "").lower()
    token_contract=str(token_contract or "").lower()
    for candidate in candidates:
        try:
            if isinstance(candidate,list):
                token_in=str(candidate[0]).lower()
                token_out=str(candidate[1]).lower()
                recipient=str(candidate[3]).lower()
                amount_in=Decimal(str(candidate[5]))
            else:
                data=str(candidate).lower()
                if not data.startswith("0x414bf389"): continue
                payload=data[10:]
                if len(payload)<8*64: continue
                words=[payload[i*64:(i+1)*64] for i in range(8)]
                token_in="0x"+words[0][-40:]
                token_out="0x"+words[1][-40:]
                recipient="0x"+words[3][-40:]
                amount_in=Decimal(int(words[5],16))
        except (ValueError,TypeError,ArithmeticError):
            continue
        if (token_in==wsda and token_out==token_contract and recipient==wallet
                and abs(amount_in-expected_native)<=Decimal(1)):
            return True
    return False

def allocate_open_lot_value(total_value, lot_quantity, wallet_quantity):
    """Allocate a whole-wallet quote to one fungible FIFO lot without duplication."""
    total=Decimal(str(total_value)); quantity=Decimal(str(lot_quantity))
    wallet=Decimal(str(wallet_quantity))
    if wallet<=0 or quantity<0:
        return None
    return total*quantity/wallet


def wsda_sell_proceeds(flows, wallet, router, zero):
    """Count final wallet receipt, or router receipt when no wallet hop exists."""
    wallet_received=sum((q for f,t,q in flows if t==wallet and f not in {zero,wallet}),Decimal(0))
    router_received=sum((q for f,t,q in flows if t==router and f not in {zero,wallet}),Decimal(0))
    # A transaction may log both pool->router and router->wallet. Count the
    # final wallet leg in that case; otherwise retain the router-only proceeds
    # used by routes that unwrap/settle through the router.
    return wallet_received if wallet_received>0 else router_received


def wsda_external_in_for_transaction(flows, wallet, router, confirmed_sell):
    """Exclude confirmed SELL receipts already counted as swap proceeds."""
    if confirmed_sell:
        return Decimal(0)
    return sum((q for f,t,q in flows if t==wallet and f not in {wallet,router}),Decimal(0))

def bot_buy_records_from_classifications(classifications, ledger_buy_rows, wsda):
    """Build BOT BUY records; PINE requires exact REAL ledger hash and token match."""
    ledger_buy_contracts={
        str(row.get("tx") or "").lower():str(row.get("token") or "").lower()
        for row in ledger_buy_rows if isinstance(row,dict)
        and str(row.get("action") or "").upper()=="BUY" and row.get("tx") and row.get("token")
    }
    records=[]
    for tx in classifications:
        if tx.get("classification")!="BUY" or not tx.get("success"): continue
        received=next((d for d in tx.get("token_deltas",[]) if d.get("direction")=="IN"
                       and str(d.get("contract") or "").lower()!=str(wsda).lower()),None)
        if not received: continue
        tx_hash=str(tx.get("hash") or "").lower()
        symbol=str(received.get("symbol") or "UNKNOWN")
        contract=str(received.get("contract") or "").lower()
        # PINE has also appeared as an external/airdrop asset. Include it only
        # when this exact successful on-chain BUY hash and token contract match
        # an automatic BUY recorded by the REAL transaction ledger.
        if symbol.upper()=="PINE" and (not tx_hash or ledger_buy_contracts.get(tx_hash)!=contract):
            continue
        records.append({"tx":tx_hash,"at":tx.get("timestamp"),
            "symbol":symbol,"contract":contract,
            "quantity":str(received.get("quantity") or "0"),"invested_sda":str(tx.get("native_value_sda") or "0")})
    return records


def bot_sell_contracts_from_ledger(ledger_sell_rows):
    """Map confirmed automatic SELL hashes to their REAL ledger token contracts."""
    return {
        str(row.get("tx") or "").lower():str(row.get("token") or "").lower()
        for row in ledger_sell_rows if isinstance(row,dict)
        and str(row.get("action") or "").upper()=="SELL" and row.get("tx") and row.get("token")
    }


def bot_closed_trade_records(closed, bot_buy_contracts, ledger_sell_rows):
    """PINE SELLs count only when exact REAL ledger hash and token both match."""
    ledger_sell_contracts=bot_sell_contracts_from_ledger(ledger_sell_rows)
    return [row for row in closed
            if str(row.get("contract") or "").lower() in bot_buy_contracts
            and (str(row.get("token") or "").upper()!="PINE"
                 or ledger_sell_contracts.get(str(row.get("sell_tx") or "").lower())
                    ==str(row.get("contract") or "").lower())]


def word(v): return f"{int(v):064x}"
def aword(a): return str(a).lower().replace("0x","").rjust(64,"0")
def calldata(token_in,token_out,fee,amount,deadline):
    return "0x414bf389"+aword(token_in)+aword(token_out)+word(fee)+aword(WALLET)+word(deadline)+word(amount)+word(0)+word(0)

def load_fee_preferences():
    try:
        d=json.loads(Path("liquidity_data.json").read_text())
        q=d.get("quotes_50_sda",{})
        out={}
        for token,item in q.items():
            if isinstance(item,dict) and str(item.get("source","")).lower() in {"historical_token","historical_buy","live_pool_probe"}:
                fee=int(item.get("fee_tier",item.get("fee",0)) or 0)
                if fee in {100,500,3000,10000}: out[token.lower()]=fee
        return out
    except Exception: return {}

FEE_PREF=load_fee_preferences()

def quote(token_in,token_out,amount,value,preferred=None):
    fees=([preferred] if preferred else [])+[x for x in (100,500,3000,10000) if x!=preferred]
    errors=[]; good=[]
    for fee in fees:
        try:
            data=calldata(token_in,token_out,fee,amount,int(time.time())+120)
            result=rpc("eth_call",[{"from":WALLET,"to":ROUTER,"data":data,"value":hex(value)},"latest"])
            n=int(result,16)
            if n>0:
                if fee==preferred: return {"amount_out_raw":str(n),"fee":fee,"error":None}
                good.append((n,fee))
        except Exception as e: errors.append(f"{fee}:{str(e)[:100]}")
    if good:
        n,fee=max(good,key=lambda x:x[0]); return {"amount_out_raw":str(n),"fee":fee,"error":None}
    return {"amount_out_raw":None,"fee":None,"error":"; ".join(errors[:4]) or "no quote"}

def main():
    chain=int(rpc("eth_chainId",[]),16)
    if chain!=CHAIN: raise RuntimeError(f"Wrong chain id {chain}")
    address=get(f"/addresses/{WALLET}")
    txs,tp=paged(f"/addresses/{WALLET}/transactions")
    transfers,xp=paged(f"/addresses/{WALLET}/token-transfers")
    internal,ip=paged(f"/addresses/{WALLET}/internal-transactions")
    holdings,hp=paged(f"/addresses/{WALLET}/tokens",{"type":"ERC-20"})
    hashes=sorted({str(x.get("hash") or "").lower() for x in txs if x.get("hash")} | {str(x.get("transaction_hash") or "").lower() for x in transfers if x.get("transaction_hash")} | {str(x.get("transaction_hash") or "").lower() for x in internal if x.get("transaction_hash")})
    txmap={str(t.get("hash") or "").lower():t for t in txs}
    details={}; errors={}; logs={}; log_errors={}
    # Address-level token transfers and internal transactions are already fully
    # paginated. Fetch transaction details concurrently, then fetch event logs
    # only for router transactions, where WSDA mint/proceeds events are needed.
    with ThreadPoolExecutor(max_workers=EXPLORER_HTTP_WORKERS) as pool:
        futures=[pool.submit(fetch_transaction_detail,h) for h in hashes]
        for i,future in enumerate(as_completed(futures),1):
            h,detail,detail_error=future.result()
            details[h]=detail
            if detail_error: errors[h]=detail_error
            if i%50==0: print(f"Transaction details {i}/{len(hashes)}",flush=True)
    router_hashes=[h for h in hashes
        if addr((details.get(h) or {}).get("to") or txmap.get(h,{}).get("to"))==ROUTER]
    def collect_router_logs(h):
        try:
            detail=details.get(h) or txmap.get(h,{})
            status=str(detail.get("status") or txmap.get(h,{}).get("status") or "").lower()
            result=str(detail.get("result") or txmap.get(h,{}).get("result") or "").lower()
            if not status or not result:
                raise LogEvidenceError("LOG_FETCH_INCOMPLETE: transaction status unavailable")
            fee=detail.get("fee") or txmap.get(h,{}).get("fee")
            if not isinstance(fee,dict) or fee.get("value") is None:
                raise LogEvidenceError("LOG_FETCH_INCOMPLETE: transaction gas unavailable")
            return h,verified_router_logs(h,status=="ok" and result=="success",fee["value"]),None
        except Exception as exc: return h,{"fetch_error":str(exc)},str(exc)
    with ThreadPoolExecutor(max_workers=EXPLORER_HTTP_WORKERS) as pool:
        futures=[pool.submit(collect_router_logs,h) for h in router_hashes]
        for i,future in enumerate(as_completed(futures),1):
            h,event_logs,log_error=future.result()
            logs[h]=event_logs
            if log_error: log_errors[h]=log_error
            if i%25==0: print(f"Router event logs {i}/{len(router_hashes)}",flush=True)
    # Keep the raw-evidence schema keys; their complete sources are the
    # paginated address-level token-transfer and internal-transaction lists.
    txtrans={}; txinternal={}
    try:
        native_index_block=int(address.get("block_number_balance_updated_at"))
        if native_index_block<=0:
            raise ValueError("non-positive indexed balance block")
        native_index_block_tag=hex(native_index_block)
        native_indexed_raw=int(rpc("eth_getBalance",[WALLET,native_index_block_tag]),16)
        native=int(rpc("eth_getBalance",[WALLET,"latest"]),16)
        native_index_state=native_balance_index_state(
            native_indexed_raw,native,address.get("coin_balance"))
    except Exception as exc:
        raise RuntimeError(
            f"NATIVE_BALANCE_INDEX_VERIFICATION_FAILED: {type(exc).__name__}: {str(exc)[:180]}"
        ) from exc
    native_indexed_sda=native_index_state["indexed_balance_sda"]
    native_index_lag_detected=native_index_state["index_lag_detected"]
    explorer_native_balance_matches=native_index_state["explorer_balance_matches"]
    token_meta={}
    for item in holdings:
        t=item.get("token") or {}
        token_meta[addr(t)]={"symbol":t.get("symbol"),"name":t.get("name"),
            "decimals":int(t.get("decimals") or 0),"address":addr(t)}
    evidence={"meta":{"chain_id":chain,"wallet":WALLET,"wsda":WSDA,"router":ROUTER,
        "retrieved_at":datetime.now(timezone.utc).isoformat(),"request_count":REQ,
        "pagination":{"transactions_pages":tp,"token_transfer_pages":xp,
            "internal_transaction_pages":ip,"token_holdings_pages":hp},
        "counts":{"transactions":len(txs),"token_transfers":len(transfers),
            "internal_transactions":len(internal),"transaction_details":len(details),
            "transaction_detail_errors":len(errors),"router_transactions_with_logs":len(logs),
            "log_fetch_errors":len(log_errors),"token_holdings":len(holdings)},
        "native_balance_wei":str(native),"native_balance_sda":str(Decimal(native)/Decimal(10**18)),
        "native_balance_indexed_wei":str(native_indexed_raw),
        "native_balance_indexed_sda":str(native_indexed_sda),
        "native_balance_index_block":native_index_block,
        "native_balance_index_lag_sda":str(native_index_state["index_lag_sda"]),
        "native_balance_index_lag_detected":native_index_lag_detected,
        "explorer_native_balance_matches":explorer_native_balance_matches},
        "address":address,"transactions":txs,"token_transfers":transfers,
        "internal_transactions":internal,"token_holdings":{"items":holdings,"next_page_params":None},
        "transaction_details":details,"transaction_logs":logs,
        "transaction_token_transfers":txtrans,"transaction_internal_transactions":txinternal,
        "detail_errors":errors,"log_errors":log_errors}
    raw_sha=dump("blockchain_raw.json",evidence)

    byhash=defaultdict(list)
    for tr in transfers: byhash[str(tr.get("transaction_hash") or "").lower()].append(tr)
    def tokenof(tr):
        t=tr.get("token") or {}; return addr(t),str(t.get("symbol") or "UNKNOWN"),int(t.get("decimals") or 0)
    def human(tr): 
        a,sym,places=tokenof(tr); return dec(rawval(tr.get("total",tr.get("value"))),places)
    def logs_for(h):
        obj=logs.get(h,{})
        return obj.get("items",[]) if isinstance(obj,dict) else (obj if isinstance(obj,list) else [])
    def wsda_flows(h):
        wallet_flows=[(addr(tr.get("from")),addr(tr.get("to")),human(tr))
                      for tr in byhash.get(h,[]) if tokenof(tr)[0]==WSDA]
        if h in logs:
            out=wsda_transfer_flows(logs_for(h))
            # Keep complete router/pool hops from logs, but merge any wallet-
            # involving WSDA transfer omitted by the log endpoint without
            # double-counting a transfer already present in the event list.
            for flow in wallet_flows:
                if flow not in out: out.append(flow)
            if out: return out
        return wallet_flows
    records=[]; classifications=[]
    for h in hashes:
        tx=txmap.get(h,{}); d=details.get(h,{})
        status=str(d.get("status") or tx.get("status") or "").lower()
        result=str(d.get("result") or tx.get("result") or "").lower()
        success=status=="ok" and result=="success"
        method=str((d.get("decoded_input") or {}).get("method_call") or d.get("method") or tx.get("method") or "").lower()
        fr,to=addr(d.get("from") or tx.get("from")),addr(d.get("to") or tx.get("to"))
        value=dec(d.get("value",tx.get("value","0")),18)
        wallet_deltas=[]; incoming=[]; outgoing=[]
        for tr in byhash.get(h,[]):
            tf,tt=addr(tr.get("from")),addr(tr.get("to")); contract,sym,places=tokenof(tr); q=human(tr)
            if tt==WALLET:
                item={"contract":contract,"symbol":sym,"quantity":str(q),"direction":"IN","type":tr.get("type")}
                wallet_deltas.append(item); incoming.append(item)
            elif tf==WALLET:
                item={"contract":contract,"symbol":sym,"quantity":str(q),"direction":"OUT","type":tr.get("type")}
                wallet_deltas.append(item); outgoing.append(item)
        nonws_in=[x for x in incoming if x["contract"]!=WSDA]
        nonws_out=[x for x in outgoing if x["contract"]!=WSDA]
        if h in log_errors:
            classifications.append({"hash":h,"timestamp":d.get("timestamp") or tx.get("timestamp"),
                "success":success,"classification":"UNRESOLVED","reason":log_errors[h]})
            continue
        ws=wsda_flows(h)
        proceeds=wsda_sell_proceeds(ws,WALLET,ROUTER,ZERO)
        burn=sum((q for f,t,q in ws if f in {ROUTER,WALLET} and t==ZERO),Decimal(0))
        kind="OTHER"
        if not success: kind="FAILED"
        elif "approve(" in method or method.startswith("approve"): kind="APPROVAL"
        elif "withdraw(" in method or method.startswith("withdraw"): kind="UNWRAP"
        elif to==ROUTER and value>0 and nonws_in and (
                any(t==ROUTER and f==ZERO for f,t,q in ws)
                or router_buy_calldata_matches(d,tx,nonws_in[0]["contract"],value,WALLET,WSDA)):
            kind="BUY"
            x=nonws_in[0]
            records.append({"hash":h,"timestamp":d.get("timestamp") or tx.get("timestamp"),
                "action":"BUY","contract":x["contract"],"symbol":x["symbol"],
                "quantity":Decimal(x["quantity"]),"cost":value,"proceeds":Decimal(0),
                "gas":dec((d.get("fee") or tx.get("fee") or {}).get("value","0"),18)})
        elif to==ROUTER and nonws_out and proceeds>0:
            kind="SELL"
            x=nonws_out[0]
            records.append({"hash":h,"timestamp":d.get("timestamp") or tx.get("timestamp"),
                "action":"SELL","contract":x["contract"],"symbol":x["symbol"],
                "quantity":Decimal(x["quantity"]),"cost":Decimal(0),"proceeds":proceeds,
                "gas":dec((d.get("fee") or tx.get("fee") or {}).get("value","0"),18)})
        elif fr==WALLET and to==WALLET: kind="SELF TRANSFER"
        elif fr==WALLET and to!=ROUTER and value>0: kind="NATIVE TRANSFER OUT"
        elif to==WALLET and fr!=WALLET and value>0: kind="NATIVE TRANSFER IN"
        elif nonws_in: kind="TOKEN TRANSFER IN"
        elif nonws_out:
            kind="TOKEN TRANSFER OUT"
            # Non-router token outflows are wallet disposals/transfers, not SELLs.
            # Consume their quantity from FIFO lots so accounting reflects the
            # actual on-chain balance without inventing sale proceeds or PnL.
            for x in nonws_out:
                records.append({"hash":h,"timestamp":d.get("timestamp") or tx.get("timestamp"),
                    "action":"TRANSFER_OUT","contract":x["contract"],"symbol":x["symbol"],
                    "quantity":Decimal(x["quantity"]),"cost":Decimal(0),
                    "proceeds":Decimal(0),"gas":Decimal(0)})
        elif value>0: kind="NATIVE TRANSFER"
        classifications.append({"hash":h,"timestamp":d.get("timestamp") or tx.get("timestamp"),
            "block":d.get("block_number") or tx.get("block_number"),"from":fr,"to":to,
            "status":status,"result":result,"success":success,"method":method,
            "classification":kind,"native_value_sda":str(value),
            "fee_sda":str(dec((d.get("fee") or tx.get("fee") or {}).get("value","0"),18)),
            "gas_used":d.get("gas_used") or tx.get("gas_used"),
            "token_deltas":wallet_deltas,"wsda_flows":[{"from":f,"to":t,"amount_sda":str(q)} for f,t,q in ws],
            "wsda_proceeds_sda":str(proceeds),"wsda_burn_sda":str(burn)})

    # Gas costs are allocated to lots, sell, approvals and linked unwrapping.
    approvals=defaultdict(list); unwraps=[]
    for h,d in details.items():
        m=str((d.get("decoded_input") or {}).get("method_call") or "")
        stamp=d.get("timestamp") or ""
        fee=dec((d.get("fee") or {}).get("value","0"),18)
        if m.startswith("approve("): approvals[addr(d.get("to"))].append({"timestamp":stamp,"fee":fee,"hash":h,"used":False})
        if m.startswith("withdraw("): unwraps.append({"timestamp":stamp,"fee":fee,"hash":h,"used":False})
    for v in approvals.values(): v.sort(key=lambda x:x["timestamp"])
    unwraps.sort(key=lambda x:x["timestamp"])
    records.sort(key=lambda x:x["timestamp"] or "")
    lots=defaultdict(deque); closed=[]; unmatched=[]; unmatched_transfer_outs=[]; transfer_outs=[]
    for r in records:
        c=r["contract"]
        if r["action"]=="BUY":
            lots[c].append({"symbol":r["symbol"],"qty":r["quantity"],"remaining":r["quantity"],
                "cost":r["cost"],"buy_gas":r["gas"],"buy_hash":r["hash"],"timestamp":r["timestamp"]})
            continue
        matches,remaining=consume_fifo_lots(lots[c],r["quantity"])
        if r["action"]=="TRANSFER_OUT":
            transferred=sum((m["qty"] for m in matches),Decimal(0))
            basis=sum((m["cost"]+m["gas"] for m in matches),Decimal(0))
            transfer_outs.append({"tx":r["hash"],"at":r["timestamp"],"contract":c,
                "symbol":r["symbol"],"quantity":str(transferred),
                "cost_basis_sda":str(basis),"buy_tx":[m["lot"]["buy_hash"] for m in matches],
                "unmatched_quantity":str(remaining)})
            if remaining>Decimal("1e-12"):
                unmatched_transfer_outs.append({"tx":r["hash"],"contract":c,"symbol":r["symbol"],
                    "unmatched_quantity":str(remaining),
                    "reason":"Token transfer out exceeds confirmed open BUY lots"})
            continue
        if remaining>Decimal("1e-12"):
            unmatched.append({"sell_tx":r["hash"],"token":r["symbol"],"contract":c,
                "unmatched_quantity":str(remaining),"proceeds_sda":str(r["proceeds"]),
                "reason":"No confirmed on-chain BUY lot in the retrieved wallet history"})
            continue
        basis=sum((m["cost"] for m in matches),Decimal(0))
        buygas=sum((m["gas"] for m in matches),Decimal(0))
        prev_sell=max([x["timestamp"] for x in closed if x["contract"]==c],default="")
        ap=[a for a in approvals.get(c,[]) if not a["used"] and a["timestamp"]>prev_sell and a["timestamp"]<=r["timestamp"]]
        ag=Decimal(0)
        if ap:
            a=ap[-1]; a["used"]=True; ag=a["fee"]
        ug=Decimal(0); unwrap_hash=None
        sell_dt=datetime.fromisoformat(r["timestamp"].replace("Z","+00:00"))
        for u in unwraps:
            if u["used"]: continue
            udt=datetime.fromisoformat(u["timestamp"].replace("Z","+00:00"))
            if 0 <= (udt-sell_dt).total_seconds() <= 120:
                ug=u["fee"]; unwrap_hash=u["hash"]; u["used"]=True; break
        gas=buygas+r["gas"]+ag+ug
        closed.append({"contract":c,"token":r["symbol"],"timestamp":r["timestamp"],"quantity_sold":str(r["quantity"]),
            "buy_cost_sda":str(basis),"sell_proceeds_sda":str(r["proceeds"]),
            "gross_pnl_sda":str(r["proceeds"]-basis),"gas_sda":str(gas),
            "net_pnl_sda":str(r["proceeds"]-basis-gas),
            "buy_tx":[m["lot"]["buy_hash"] for m in matches],"sell_tx":r["hash"],
            "approval_gas_sda":str(ag),"unwrap_tx":unwrap_hash,
            "gas_components":{"entry_gas":str(buygas),"sell_gas":str(r["gas"]),
                "approval_gas":str(ag),"unwrap_gas":str(ug)}})

    open_lots=[]
    for c,queue in lots.items():
        for lot in queue:
            if lot["remaining"]>Decimal("1e-18"):
                ratio=lot["remaining"]/lot["qty"]
                open_lots.append({"contract":c,"token":lot["symbol"],"quantity":str(lot["remaining"]),
                    "cost_basis_sda":str(lot["cost"]*ratio),"entry_gas_sda":str(lot["buy_gas"]*ratio),
                    "total_cost_basis_sda":str((lot["cost"]+lot["buy_gas"])*ratio),
                    "buy_tx":lot["buy_hash"],"timestamp":lot["timestamp"]})

    # Fetch the current on-chain holdings and quote every token with eth_call only.
    fee_by_token=FEE_PREF
    reject_duplicate_wallet_holdings(holdings)
    holding_rows=[]
    for item in holdings:
        t=item.get("token") or {}; c=addr(t); places=int(t.get("decimals") or 0)
        q=dec(item.get("value","0"),places)
        holding_rows.append({"contract":c,"symbol":t.get("symbol") or c[:10],
            "name":t.get("name"),"decimals":places,"quantity":str(q),"amount_raw":str(item.get("value","0"))})
    def price_one(h):
        try:
            h.update(verify_token_balance(h["contract"],WALLET,h["amount_raw"],h["decimals"]))
        except Exception as exc:
            h.update({"balance_verified":False,"decimals_verified":False,
                "onchain_decimals":None,"onchain_balance_raw":None,
                "explorer_balance_raw":str(h.get("amount_raw")),
                "integrity_error":f"{type(exc).__name__}: {str(exc)[:180]}"})
        if h.get("balance_verified") is not True or h.get("decimals_verified") is not True:
            reason=h.get("integrity_error") or "on-chain balance/decimals verification failed"
            h.update({"spot_price_sda":None,"spot_value_sda":None,"buy_quote_fee":None,
                "buy_quote_error":reason,"exit_quote_sda":None,"exit_quote_fee":None,
                "exit_quote_error":reason})
            return h
        if h["contract"]==WSDA:
            h.update({"spot_price_sda":1.0,"spot_value_sda":float(Decimal(h["quantity"])),
                "spot_quote_timestamp":datetime.now(timezone.utc).isoformat(),
                "buy_quote_error":None,"exit_quote_sda":str(Decimal(h["quantity"])),
                "exit_quote_fee":None,"exit_quote_error":None,
                "exit_quote_timestamp":datetime.now(timezone.utc).isoformat()}); return h
        pref=fee_by_token.get(h["contract"])
        bq=quote(WSDA,h["contract"],10**18,10**18,pref)
        spot_quote_timestamp=datetime.now(timezone.utc).isoformat()
        if bq["amount_out_raw"]:
            out=dec(bq["amount_out_raw"],h["decimals"])
            price=Decimal(1)/out if out>0 else None
            h.update({"spot_price_sda":float(price) if price else None,
                "spot_value_sda":float(Decimal(h["quantity"])*price) if price else None,
                "spot_quote_timestamp":spot_quote_timestamp,
                "buy_quote_fee":bq["fee"],"buy_quote_error":None})
        else:
            h.update({"spot_price_sda":None,"spot_value_sda":None,
                "spot_quote_timestamp":spot_quote_timestamp,"buy_quote_fee":None,
                "buy_quote_error":bq["error"]})
        # Full-balance SELL quotes are retained separately for executable liquidation evidence.
        amount=int(h["amount_raw"])
        if amount>0:
            sq=quote(h["contract"],WSDA,amount,0,pref)
            h.update({"exit_quote_sda":str(dec(sq["amount_out_raw"],18)) if sq["amount_out_raw"] else None,
                "exit_quote_fee":sq["fee"],"exit_quote_error":sq["error"],
                "exit_quote_timestamp":datetime.now(timezone.utc).isoformat()})
        else:
            h.update({"exit_quote_sda":"0","exit_quote_fee":None,"exit_quote_error":None,
                "exit_quote_timestamp":datetime.now(timezone.utc).isoformat()})
        return h
    with ThreadPoolExecutor(max_workers=4) as pool:
        priced=list(pool.map(price_one,holding_rows))
    holdmap={h["contract"]:h for h in priced}
    open_positions=[]; residual_dust=[]; open_value=Decimal(0); open_cost=Decimal(0); open_complete=True
    open_quantity_by_contract=defaultdict(Decimal)
    for lot in open_lots:
        if Decimal(lot["quantity"])>DUST_TOKEN_QUANTITY:
            open_quantity_by_contract[lot["contract"]]+=Decimal(lot["quantity"])
    for lot in open_lots:
        c=lot["contract"]; h=holdmap.get(c)
        qty=Decimal(lot["quantity"]); cost=Decimal(lot["total_cost_basis_sda"])
        if qty<=DUST_TOKEN_QUANTITY:
            residual_dust.append(lot)
            continue
        wallet_qty=Decimal(h["quantity"]) if h else Decimal(0)
        total_open_qty=open_quantity_by_contract[c]
        if not h or wallet_qty < total_open_qty-Decimal("0.00000001"):
            open_complete=False; current=None; err="wallet balance does not cover aggregate FIFO open lots"
        else:
            full_value=h.get("exit_quote_sda")
            err=h.get("exit_quote_error") if full_value is None else None
            current=allocate_open_lot_value(full_value,qty,wallet_qty) if full_value is not None else None
            if current is None: open_complete=False
        market_value=h.get("spot_value_sda") if h else None
        indicative_current=allocate_open_lot_value(market_value,qty,wallet_qty) if market_value is not None and wallet_qty>0 else None
        sell_value=h.get("exit_quote_sda") if h else None
        executable_sell_value=allocate_open_lot_value(sell_value,qty,wallet_qty) if sell_value is not None and wallet_qty>0 else None
        pnl=current-cost if current is not None else None
        if current is not None: open_value+=current
        open_cost+=cost
        open_positions.append({**lot,"decimals":int(token_meta.get(c,{}).get("decimals") or 0),
            "current_value_sda":str(current) if current is not None else None,
            "indicative_value_sda":str(indicative_current) if indicative_current is not None else None,
            "market_price_sda":str(h.get("spot_price_sda")) if h and h.get("spot_price_sda") is not None else None,
            "market_price_timestamp":h.get("spot_quote_timestamp") if h else None,
            "open_pnl_sda":str(pnl) if pnl is not None else None,
            "value_method":"pro-rata full-balance PinetSwap SELL eth_call" if current is not None else "UNAVAILABLE — full-balance SELL quote missing",
            "executable_sell_value_sda":str(executable_sell_value) if executable_sell_value is not None else None,
            "executable_sell_quote_status":"VERIFIED" if executable_sell_value is not None else ("UNAVAILABLE" if h else "UNVERIFIED"),
            "executable_sell_quote_timestamp":h.get("exit_quote_timestamp") if h and executable_sell_value is not None else None,
            "executable_sell_quote_error":h.get("exit_quote_error") if h and executable_sell_value is None else None,
            "valuation_error":err})
    realized_gross=sum((Decimal(x["gross_pnl_sda"]) for x in closed),Decimal(0))
    realized_net=sum((Decimal(x["net_pnl_sda"]) for x in closed),Decimal(0))
    open_pnl=open_value-open_cost if open_complete else None
    total_pnl=realized_net+open_pnl if open_pnl is not None and not unmatched else None
    native_sda=Decimal(native)/Decimal(10**18)
    wsda_qty=Decimal(holdmap.get(WSDA,{}).get("quantity","0"))
    token_market_value=sum((Decimal(str(h["spot_value_sda"])) for h in priced
        if h["contract"]!=WSDA and h.get("balance_verified") is True
        and h.get("decimals_verified") is True and h.get("spot_value_sda") is not None),Decimal(0))
    token_executable_sell_value=sum((Decimal(str(h["exit_quote_sda"])) for h in priced
        if h["contract"]!=WSDA and h.get("balance_verified") is True
        and h.get("decimals_verified") is True and h.get("exit_quote_sda") is not None),Decimal(0))
    unpriced=[{"token":h["symbol"],"contract":h["contract"],"quantity":h["quantity"],
        "decimals":int(h.get("decimals") or 0),"onchain_decimals":h.get("onchain_decimals"),
        "onchain_balance_raw":h.get("onchain_balance_raw"),"explorer_balance_raw":h.get("explorer_balance_raw"),
        "balance_verified":h.get("balance_verified") is True,"decimals_verified":h.get("decimals_verified") is True,
        "valuation_status":"UNAVAILABLE" if h.get("balance_verified") is True and h.get("decimals_verified") is True else "UNVERIFIED",
        "price_sda":None,"price_timestamp":None,"price_source":None,
        "failure_reason":(h.get("integrity_error") or h.get("buy_quote_error") or "no fresh verified 1 SDA spot mark")}
        for h in priced if not is_user_confirmed_zero_value(h)
            and not (h.get("balance_verified") is True and h.get("decimals_verified") is True
            and (h["contract"]==WSDA or h.get("spot_value_sda") is not None))]
    sell_quote_unavailable=[{"token":h["symbol"],"contract":h["contract"],"quantity":h["quantity"],
        "spot_mark_value_sda":str(h.get("spot_value_sda")) if h.get("spot_value_sda") is not None else None,
        "quote_error":h.get("exit_quote_error"),"fee_tier":h.get("exit_quote_fee")}
        for h in priced if h["contract"]!=WSDA and h.get("balance_verified") is True
            and h.get("decimals_verified") is True and h.get("exit_quote_sda") is None]
    wsda_asset_for_value=next((h for h in priced if h["contract"]==WSDA),None)
    wsda_balance_verified_for_value=bool(wsda_asset_for_value
        and wsda_asset_for_value.get("balance_verified") is True
        and wsda_asset_for_value.get("decimals_verified") is True)
    wsda_value_for_portfolio=(Decimal(str(wsda_asset_for_value["quantity"]))
        if wsda_balance_verified_for_value else Decimal(0))
    if wsda_asset_for_value is None:
        unpriced.append({"token":"WSDA","contract":WSDA,"quantity":None,"decimals":18,
            "balance_verified":False,"decimals_verified":False,"valuation_status":"UNVERIFIED",
            "price_sda":None,"price_timestamp":None,"price_source":None,"fee_tier":None,
            "failure_reason":"WSDA balance row missing from explorer response"})
    wallet_value_partial=native_sda+wsda_value_for_portfolio+token_market_value
    wallet_executable_sell_value_partial=native_sda+wsda_value_for_portfolio+token_executable_sell_value
    wallet_value_complete=not unpriced and not native_index_lag_detected and explorer_native_balance_matches
    wallet_value_lower_bound=bool(native_sda>=0 and not native_index_lag_detected
        and explorer_native_balance_matches and wsda_balance_verified_for_value
        and all(x.get("balance_verified") is True and x.get("decimals_verified") is True for x in priced))
    wallet_executable_sell_value_complete=bool(not sell_quote_unavailable
        and all(x.get("balance_verified") is True and x.get("decimals_verified") is True for x in priced)
        and not native_index_lag_detected and explorer_native_balance_matches and wsda_balance_verified_for_value)

    # Native cash-flow reconciliation includes the wallet's opening balance at
    # the block immediately before the first indexed wallet activity. The old
    # zero-origin equation silently treated a pre-existing balance as a delta.
    # Internal native transfers are also included (notably WSDA unwrap payouts).
    history_blocks=[]
    for item in txs+transfers+internal:
        try:
            if item.get("block_number") is not None:
                block_value=item.get("block_number")
                history_blocks.append(int(block_value,0) if isinstance(block_value,str) else int(block_value))
        except (TypeError,ValueError):
            continue
    if not history_blocks:
        raise RuntimeError("Cannot establish opening native balance: no indexed wallet block")
    first_wallet_block=min(history_blocks)
    opening_block=hex(max(0,first_wallet_block-1))
    opening_native_raw=int(rpc("eth_getBalance",[WALLET,opening_block]),16)
    opening_native=Decimal(opening_native_raw)/Decimal(10**18)
    opening_wsda_raw=int(rpc("eth_call",[{"to":WSDA,"data":"0x70a08231"+aword(WALLET)},opening_block]),16)
    opening_wsda=Decimal(opening_wsda_raw)/Decimal(10**18)

    wallet_fees=Decimal(0); native_in=Decimal(0); native_out=Decimal(0); router_buy_spend=Decimal(0)
    buy_hashes={r["hash"] for r in records if r["action"]=="BUY"}
    top_level_by_hash={h:(details.get(h) or txmap.get(h,{ })) for h in hashes}
    top_level_value_by_hash={h:dec(top_level_by_hash[h].get("value","0"),18) for h in hashes}
    top_level_to_by_hash={h:addr(top_level_by_hash[h].get("to")) for h in hashes}
    top_level_success_by_hash={h:(
        str(top_level_by_hash[h].get("status") or "").lower()=="ok"
        and str(top_level_by_hash[h].get("result") or "").lower()=="success"
    ) for h in hashes}
    # Transaction-detail endpoints can return JSON null for valid hashes.
    # Use the already-fetched address transaction as the authoritative fallback.
    for h in hashes:
        d=details.get(h)
        if not isinstance(d,dict) or not d:
            d=txmap.get(h,{})
        fee=dec((d.get("fee") or {}).get("value","0"),18)
        if addr(d.get("from"))==WALLET: wallet_fees+=fee
        val=dec(d.get("value","0"),18) if top_level_success_by_hash.get(h,False) else Decimal(0)
        fr,to=addr(d.get("from")),addr(d.get("to"))
        if val>0 and to==WALLET and fr not in {WALLET,WSDA}:
            native_in+=val
        elif val>0 and fr==WALLET and to not in {WALLET,WSDA}:
            if h in buy_hashes and to==ROUTER:
                router_buy_spend+=val
            else:
                native_out+=val
    # Internal value transfers are separate from top-level transaction values.
    # Skip traces for transactions whose wallet-paid top-level value was already
    # counted, avoiding double counting the same native transfer.
    for item in internal:
        if not isinstance(item,dict): continue
        if str(item.get("success",True)).lower() in {"false","0","no"}: continue
        if str(item.get("is_error",False)).lower() in {"true","1","yes"}: continue
        tx_hash=str(item.get("transaction_hash") or item.get("hash") or "").lower()
        if tx_hash in top_level_success_by_hash and not top_level_success_by_hash[tx_hash]: continue
        fr,to=addr(item.get("from")),addr(item.get("to"))
        value=dec(rawval(item.get("value")),18)
        if value<=0: continue
        # Ignore only an internal trace that duplicates the top-level wallet
        # transfer itself; other internal receipts/refunds remain in the ledger.
        if (fr==WALLET and to==top_level_to_by_hash.get(tx_hash)
                and value==top_level_value_by_hash.get(tx_hash,Decimal(0))):
            continue
        # WSDA wrapping/unwrapping is already represented by the final WSDA
        # balance and confirmed swap proceeds; counting its native trace again
        # would double count the same value.
        if fr==WSDA or to==WSDA: continue
        if to==WALLET and fr!=WALLET: native_in+=value
        elif fr==WALLET and to!=WALLET: native_out+=value
    wsda_external_in=Decimal(0); wsda_external_out=Decimal(0); wsda_router_spend=Decimal(0)
    confirmed_sell_hashes={r["hash"] for r in records if r["action"]=="SELL"}
    for h in hashes:
        if h in log_errors:
            continue
        flows=wsda_flows(h)
        wsda_external_in+=wsda_external_in_for_transaction(
            flows,WALLET,ROUTER,h in confirmed_sell_hashes)
        for fr,to,amount in flows:
            if fr==WALLET and to==ROUTER:
                wsda_router_spend+=amount
            elif fr==WALLET and to not in {WALLET,ROUTER,ZERO}:
                wsda_external_out+=amount
    all_proceeds=sum((r["proceeds"] for r in records if r["action"]=="SELL"),Decimal(0))
    residual_wsda=wsda_qty
    expected=native_cash_expected(opening_native,opening_wsda,native_in,native_out,
        router_buy_spend,wsda_external_in,wsda_external_out,wsda_router_spend,
        all_proceeds,residual_wsda,wallet_fees)
    # The transaction history is indexed by Blockscout. Reconcile it against
    # the RPC balance at Blockscout's own balance-update block, not latest.
    # Keep the latest RPC balance for the displayed wallet value and flag any
    # difference as index lag so the snapshot cannot be marked current.
    cash_delta=native_indexed_sda-expected

    # Compare, never substitute, the bot ledger with blockchain facts.
    ledger=None; ledger_error=None
    try:
        u="https://raw.githubusercontent.com/devilgest1704/sda-scanner/main/real_trade_state.json"
        rr=requests.get(u,timeout=(10,30)); rr.raise_for_status(); ledger=rr.json()
    except Exception as e: ledger_error=str(e)
    ledger_trades=(ledger or {}).get("trades",[]) if isinstance(ledger,dict) else []
    ledger_positions=(ledger or {}).get("positions",{}) if isinstance(ledger,dict) else {}
    ledger_times=[str(x.get("at") or "") for x in ledger_trades if x.get("at")]
    ledger_start=min(ledger_times) if ledger_times else ""
    ledger_start_day=ledger_start[:10] if ledger_start else ""
    def after_ledger_start(r):
        return not ledger_start_day or str(r.get("timestamp") or "")[:10]>=ledger_start_day
    chain_buys={r["hash"] for r in records if r["action"]=="BUY"}
    chain_sells={r["hash"] for r in records if r["action"]=="SELL"}
    chain_buys_current={r["hash"] for r in records if r["action"]=="BUY" and after_ledger_start(r)}
    chain_sells_current={r["hash"] for r in records if r["action"]=="SELL" and after_ledger_start(r)}
    ledger_buys={str(x.get("tx") or "").lower() for x in ledger_trades if str(x.get("action","")).upper()=="BUY" and x.get("tx")}
    ledger_sells={str(x.get("tx") or "").lower() for x in ledger_trades if str(x.get("action","")).upper()=="SELL" and x.get("tx")}
    ledger_buys_current={str(x.get("tx") or "").lower() for x in ledger_trades if str(x.get("action","")).upper()=="BUY" and x.get("tx") and (not ledger_start or str(x.get("at") or "")>=ledger_start)}
    ledger_sells_current={str(x.get("tx") or "").lower() for x in ledger_trades if str(x.get("action","")).upper()=="SELL" and x.get("tx") and (not ledger_start or str(x.get("at") or "")>=ledger_start)}
    manual_rows=[x for x in ledger_trades if str(x.get("action","")).upper()=="SELL" and not x.get("tx")]
    manual_matches=[]; manual_unmatched=[]
    for m in manual_rows:
        candidates=[]
        for r in records:
            if r["action"]!="SELL" or r["contract"]!=str(m.get("token") or "").lower(): continue
            if not after_ledger_start(r): continue
            try:
                delta=abs((datetime.fromisoformat(str(r["timestamp"]).replace("Z","+00:00"))-
                    datetime.fromisoformat(str(m.get("at")).replace("Z","+00:00"))).total_seconds())
            except Exception: delta=999999
            amount_delta=abs(Decimal(str(m.get("amount_sda") or "0"))-r["proceeds"])
            if delta<=600 and amount_delta<=Decimal("0.001"):
                candidates.append((delta,amount_delta,r))
        if len(candidates)==1:
            delta,amount_delta,r=candidates[0]
            manual_matches.append({"ledger_at":m.get("at"),"token":m.get("symbol"),
                "matched_sell_tx":r["hash"],"time_delta_seconds":delta,
                "proceeds_delta_sda":str(amount_delta),"ledger_pnl_sda":m.get("pnl_sda"),
                "blockchain_gross_pnl_sda":next((x["gross_pnl_sda"] for x in closed if x["sell_tx"]==r["hash"]),None)})
        else: manual_unmatched.append(m)
    matched_manual_hashes={x["matched_sell_tx"] for x in manual_matches}
    ledger_contracts={str(k).lower() for k in ledger_positions}
    # Build BOT ownership classification before the full report consumes
    # wallet_assets. Only confirmed BOT BUY evidence and meaningful open FIFO
    # lots are included; manual/external wallet balances remain separate.
    bot_buy_records=bot_buy_records_from_classifications(classifications,ledger_trades,WSDA)
    bot_buy_contracts={str(x["contract"]).lower() for x in bot_buy_records}
    bot_quantities_by_contract=bot_owned_quantities_from_open_lots(open_lots,bot_buy_contracts)
    bot_active_contracts=set(bot_quantities_by_contract)
    bot_cost_basis_by_contract=defaultdict(Decimal)
    for position in open_positions:
        contract=str(position.get("contract") or "").lower()
        if contract in bot_active_contracts:
            bot_cost_basis_by_contract[contract]+=Decimal(str(position.get("total_cost_basis_sda") or "0"))
    valuation_retrieved_at=datetime.now(timezone.utc).isoformat()
    wallet_assets=wallet_asset_valuations(
        priced,bot_active_contracts,ledger_contracts,WSDA,valuation_retrieved_at,
        bot_quantities_by_contract,bot_cost_basis_by_contract)
    open_lot_diagnostics=open_lot_ledger_diagnostics(ledger_contracts,open_lots)
    historical_buys=sorted(r["hash"] for r in records if r["action"]=="BUY" and ledger_start and str(r["timestamp"])<ledger_start)
    historical_sells=sorted(r["hash"] for r in records if r["action"]=="SELL" and ledger_start and str(r["timestamp"])<ledger_start)
    discrepancies={
        "ledger_missing_buy_tx":sorted(chain_buys_current-ledger_buys_current),
        "ledger_buy_not_onchain":sorted(ledger_buys_current-chain_buys_current),
        "ledger_missing_sell_tx":sorted(chain_sells_current-ledger_sells_current-matched_manual_hashes),
        "ledger_sell_not_onchain":sorted(ledger_sells_current-chain_sells_current),
        "manual_sell_matches":manual_matches,
        "manual_sells_without_tx_unmatched":manual_unmatched,
        "historical_onchain_buys_before_ledger_start":historical_buys,
        "historical_onchain_sells_before_ledger_start":historical_sells,
        "ledger_positions_without_meaningful_open_lot":open_lot_diagnostics["ledger_positions_without_meaningful_open_lot"],
        "blockchain_open_lots_missing_from_ledger":open_lot_diagnostics["blockchain_open_lots_missing_from_ledger"],
        "ledger_start_timestamp":ledger_start or None,
        "ledger_fetch_error":ledger_error
    }
    # Current token balances include external/airdrop holdings. Their basis is
    # intentionally not invented; they are disclosed separately.
    known_contracts={x["contract"] for x in open_lots}
    external_assets=[h for h in priced if h["contract"] not in known_contracts and h["contract"]!=WSDA]
    for asset in external_assets:
        asset["transfer_in_txs"]=[{"hash":tr.get("transaction_hash"),"timestamp":tr.get("timestamp"),
            "from":addr(tr.get("from")),"quantity":str(dec(rawval(tr.get("total",tr.get("value"))),
                (tr.get("total") or {}).get("decimals") or (tr.get("token") or {}).get("decimals") or 0))}
            for tr in transfers if addr(tr.get("to"))==WALLET and addr(tr.get("token"))==asset["contract"]]
    # Flag plausible but non-atomic native-payment/token-transfer pairs; do not
    # silently treat them as confirmed swaps or assign their basis to FIFO.
    candidate_external_pairs=[]
    for h,d in details.items():
        if addr(d.get("from"))!=WALLET or addr(d.get("to")) in {ROUTER,WALLET}: continue
        paid=dec(d.get("value","0"),18)
        if paid<=0: continue
        try: pay_dt=datetime.fromisoformat(str(d.get("timestamp")).replace("Z","+00:00"))
        except Exception: continue
        recipient=addr(d.get("to"))
        for tr in transfers:
            if addr(tr.get("from"))!=recipient or addr(tr.get("to"))!=WALLET: continue
            token=tr.get("token") or {}
            if addr(token)==WSDA: continue
            try: recv_dt=datetime.fromisoformat(str(tr.get("timestamp")).replace("Z","+00:00"))
            except Exception: continue
            delta=(recv_dt-pay_dt).total_seconds()
            if 0<=delta<=120:
                candidate_external_pairs.append({"payment_tx":h,"payment_sda":str(paid),
                    "counterparty":recipient,"token_transfer_tx":tr.get("transaction_hash"),
                    "token":token.get("symbol"),"token_contract":addr(token),
                    "token_quantity":str(dec(rawval(tr.get("total",tr.get("value"))),
                        (tr.get("total") or {}).get("decimals") or token.get("decimals") or 0)),
                    "seconds_between":delta,"classification":"POSSIBLE OTC/EXTERNAL ACQUISITION — NOT A CONFIRMED SWAP"})
    external_unknown_basis_hashes=sorted({str(tr.get("transaction_hash") or "").lower()
        for tr in transfers if addr(tr.get("to"))==WALLET and addr(tr.get("token")) in {x["contract"] for x in external_assets}})
    tx_by_hash={str(x.get("hash") or "").lower():x for x in txs}
    def block_of(h): return tx_by_hash.get(h,{}).get("block_number")
    dates=[x.get("timestamp") for x in details.values() if x.get("timestamp")] or [x.get("timestamp") for x in txs if x.get("timestamp")]
    blocks=[x.get("block_number") for x in details.values() if x.get("block_number") is not None] or [x.get("block_number") for x in txs if x.get("block_number") is not None]
    failed=[x for x in classifications if not x["success"]]
    blockers=[]
    if unmatched: blockers.extend([x["sell_tx"] for x in unmatched])
    blockers.extend(external_unknown_basis_hashes)
    if errors: blockers.extend(errors.keys())
    if log_errors: blockers.extend(log_errors.keys())
    if not open_complete: blockers.extend(x["buy_tx"] for x in open_positions if x["current_value_sda"] is None)
    if unpriced: blockers.extend(x["contract"] for x in unpriced)
    if abs(cash_delta)>Decimal("0.00000001"): blockers.append("NATIVE_CASH_RECONCILIATION_DELTA")
    if native_index_lag_detected: blockers.append("NATIVE_BALANCE_INDEX_LAG")
    if not explorer_native_balance_matches: blockers.append("EXPLORER_NATIVE_BALANCE_MISMATCH")
    if discrepancies["ledger_missing_sell_tx"]: blockers.extend(discrepancies["ledger_missing_sell_tx"])
    if discrepancies["ledger_positions_without_meaningful_open_lot"]: blockers.extend(discrepancies["ledger_positions_without_meaningful_open_lot"])
    blockers=sorted(set(blockers))
    net_values=[Decimal(x["net_pnl_sda"]) for x in closed]
    wins=[x for x in net_values if x>0]; losses=[x for x in net_values if x<0]
    stats={"wins":len(wins),"losses":len(losses),"win_rate_pct":float(Decimal(len(wins))*100/Decimal(len(net_values))) if net_values else None,
        "avg_win_sda":str(sum(wins,Decimal(0))/len(wins)) if wins else None,
        "avg_loss_sda":str(sum(losses,Decimal(0))/len(losses)) if losses else None,
        "best_trade":max(closed,key=lambda x:Decimal(x["net_pnl_sda"])) if closed else None,
        "worst_trade":min(closed,key=lambda x:Decimal(x["net_pnl_sda"])) if closed else None}
    report={"schema_version":2,"wallet":WALLET,"chain_id":CHAIN,"source":"Sidra Blockscout REST API v2 + read-only JSON-RPC eth_call",
        "raw_evidence_sha256":raw_sha,"retrieval":{**evidence["meta"],"retry_attempts":RETRIES,"request_count":REQ},
        "retry_attempts":RETRIES,
        "blockchain_range":{"first_timestamp":min(dates) if dates else None,"latest_timestamp":max(dates) if dates else None,
            "first_block":min(blocks) if blocks else None,"latest_block":max(blocks) if blocks else None},
        "counts":{"normal_transactions":len(txs),"token_transfers":len(transfers),"internal_transactions":len(internal),
            "failed_transactions":len(failed),"confirmed_buys":len([r for r in records if r["action"]=="BUY"]),
            "confirmed_sells":len([r for r in records if r["action"]=="SELL"]),
            "approvals":sum(x["classification"]=="APPROVAL" for x in classifications),
            "unwraps":sum(x["classification"]=="UNWRAP" for x in classifications)},
        "classifications":classifications,"closed_trades":closed,"unmatched_sells":unmatched,
        "external_transfer_outs":transfer_outs,"unmatched_transfer_outs":unmatched_transfer_outs,
        "realized_pnl_gross_sda":str(realized_gross),"realized_pnl_net_sda":str(realized_net),
        "open_positions":open_positions,"residual_dust":residual_dust,"open_cost_basis_sda":str(open_cost),
        "open_market_value_sda":str(open_value) if open_complete else None,
        "open_pnl_sda":str(open_pnl) if open_pnl is not None else None,
        "total_pnl_sda":str(total_pnl) if total_pnl is not None else None,"statistics":stats,
        "external_flows":{"opening_native_balance_sda":str(opening_native),
            "opening_wsda_balance_sda":str(opening_wsda),
            "native_deposits_sda":str(native_in),"native_withdrawals_and_other_out_sda":str(native_out),
            "router_buy_spend_sda":str(router_buy_spend),
            "wsda_external_in_sda":str(wsda_external_in),
            "wsda_external_out_sda":str(wsda_external_out),
            "wsda_router_spend_sda":str(wsda_router_spend),
            "all_swap_proceeds_sda":str(all_proceeds),
            "wallet_paid_gas_sda":str(wallet_fees),"cash_reconciliation_expected_sda":str(expected),
            "native_balance_sda":str(native_sda),
            "native_balance_indexed_sda":str(native_indexed_sda),
            "native_balance_index_block":native_index_block,
            "native_balance_index_lag_sda":str(native_index_state["index_lag_sda"]),
            "native_balance_index_lag_detected":native_index_lag_detected,
            "explorer_native_balance_matches":explorer_native_balance_matches,
            "cash_reconciliation_delta_sda":str(cash_delta)},
        "residual_wsda_sda":str(residual_wsda),"current_wallet_value_sda":str(wallet_value_partial),
        "current_wallet_value_complete":wallet_value_complete,"unpriced_assets":unpriced,
        "wallet_asset_valuations":wallet_assets,
        "external_or_unknown_basis_assets":external_assets,"candidate_external_purchase_pairs":candidate_external_pairs,
        "external_unknown_basis_transfer_hashes":external_unknown_basis_hashes,
        "partial_confirmed_trading_pnl_sda":str(realized_net+open_pnl) if open_pnl is not None else None,
        "ledger_discrepancies":discrepancies,"log_fetch_errors":log_errors,
        "reconciliation_status":"COMPLETE" if not blockers else "INCOMPLETE",
        "unresolved_hashes_or_items":blockers,
        "method":{"lot_matching":"FIFO","buy_cost":"confirmed native SDA value in successful router swap",
            "sell_proceeds":"WSDA Transfer logs from pool to router/wallet, WSDA valued 1:1 SDA",
            "gas":"wallet-paid transaction fees; entry gas prorated across FIFO quantities; sell gas, associated approval and linked unwrap gas allocated",
            "market_value":"read-only PinetSwap 1 SDA BUY-side spot marks for indicative portfolio value; full-balance SELL eth_call reported separately as executable liquidation evidence",
            "external_assets":"not assigned invented acquisition basis; disclosed separately",
            "token_transfer_outs":"FIFO reduce open bot lots; no sale proceeds or realized PnL inferred",
            "trading_side_effects":"none; eth_call and explorer GET only"},
        "validation":{"all_pagination_exhausted":True,"detail_fetch_errors":errors,
            "log_fetch_errors":log_errors,
            "cash_reconciliation_zero":abs(cash_delta)<=Decimal("0.00000001"),
            "native_balance_index_verified":explorer_native_balance_matches,
            "native_balance_index_lag_zero":not native_index_lag_detected,
            "native_balance_index_block":native_index_block,
            "open_positions_valued":open_complete,"wallet_value_complete":wallet_value_complete,
            "unmatched_sell_count":len(unmatched),"ledger_loaded":ledger is not None}}
    # BOT accounting is narrower than wallet accounting: only successful,
    # wallet-funded router BUYs and FIFO-matched SELLs have verified bot basis.
    # Only verified on-chain router BUYs enter BOT accounting. PINE additionally
    # requires exact ownership evidence from the existing REAL transaction ledger.
    verified_bot_sell_contracts=bot_sell_contracts_from_ledger(ledger_trades)
    bot_closed_trades=bot_closed_trade_records(closed,bot_buy_contracts,ledger_trades)
    bot_open_positions=[]
    for p in open_positions:
        contract=str(p.get("contract") or "").lower()
        quantity=Decimal(str(p.get("quantity") or "0"))
        if contract not in bot_buy_contracts or quantity<=DUST_TOKEN_QUANTITY:
            continue
        pnl=Decimal(str(p["open_pnl_sda"])) if p.get("open_pnl_sda") is not None else None
        value=Decimal(str(p.get("current_value_sda"))) if p.get("current_value_sda") is not None else None
        cost=Decimal(str(p.get("total_cost_basis_sda") or "0"))
        bot_open_positions.append({"token":contract,"symbol":p.get("token") or "UNKNOWN","quantity":str(quantity),
            "decimals":int(token_meta.get(contract,{}).get("decimals") or 0),
            "value_sda":str(value) if value is not None else None,
            "indicative_value_sda":p.get("indicative_value_sda"),
            "market_price_sda":p.get("market_price_sda"),"market_price_timestamp":p.get("market_price_timestamp"),
            "cost_basis_sda":str(cost),
            "open_pnl_sda":str(pnl) if pnl is not None else None,"pnl_pct":str(pnl/cost*100) if pnl is not None and cost>0 else None,
            "executable_sell_value_sda":p.get("executable_sell_value_sda"),
            "executable_sell_quote_status":p.get("executable_sell_quote_status"),
            "executable_sell_quote_timestamp":p.get("executable_sell_quote_timestamp"),
            "executable_sell_quote_error":p.get("executable_sell_quote_error"),
            "buy_tx":p.get("buy_tx"),"at":p.get("timestamp")})
    bot_open_positions.sort(key=lambda x:x["symbol"])
    bot_closed_trades.sort(key=lambda x:(str(x.get("timestamp") or ""),str(x.get("sell_tx") or "")),reverse=True)
    bot_net_values=[Decimal(x["net_pnl_sda"]) for x in bot_closed_trades]
    bot_wins=[x for x in bot_net_values if x>0]
    bot_losses=[x for x in bot_net_values if x<0]
    bot_realized=sum(bot_net_values,Decimal(0))
    bot_open_complete=all(x["value_sda"] is not None and x["open_pnl_sda"] is not None for x in bot_open_positions)
    bot_open_pnl=(sum((Decimal(x["open_pnl_sda"]) for x in bot_open_positions),Decimal(0))
                  if bot_open_complete else None)
    bot_total=bot_realized+bot_open_pnl if bot_open_pnl is not None else None
    bot_open_indicative_complete=all(x.get("indicative_value_sda") is not None for x in bot_open_positions)
    bot_open_indicative_value=sum((Decimal(str(x["indicative_value_sda"])) for x in bot_open_positions
        if x.get("indicative_value_sda") is not None),Decimal(0))
    wsda_asset=next((x for x in priced if x["contract"]==WSDA),None)
    wsda_balance_verified=bool(wsda_asset and wsda_asset.get("balance_verified") is True
                               and wsda_asset.get("decimals_verified") is True)
    wsda_value_for_portfolio=(Decimal(str(wsda_asset["quantity"])) if wsda_balance_verified else Decimal(0))
    bot_open_value=sum((Decimal(str(x["indicative_value_sda"])) for x in bot_open_positions
                        if x.get("indicative_value_sda") is not None),Decimal(0))
    bot_portfolio_value=native_sda+wsda_value_for_portfolio+bot_open_value
    bot_portfolio_complete=(bot_open_indicative_complete and wsda_balance_verified
                            and not native_index_lag_detected and explorer_native_balance_matches
                            and abs(cash_delta)<=Decimal("0.00000001"))
    bot_unmatched=[x for x in unmatched if str(x.get("contract") or "").lower() in bot_buy_contracts
                   and (str(x.get("token") or "").upper()!="PINE"
                        or verified_bot_sell_contracts.get(str(x.get("sell_tx") or "").lower()) == str(x.get("contract") or "").lower())]
    bot_blockers=[]
    if errors: bot_blockers.extend(sorted(errors))
    if log_errors: bot_blockers.extend(sorted(log_errors))
    if abs(cash_delta)>Decimal("0.00000001"): bot_blockers.append("NATIVE_CASH_RECONCILIATION_DELTA")
    if native_index_lag_detected: bot_blockers.append("NATIVE_BALANCE_INDEX_LAG")
    if not explorer_native_balance_matches: bot_blockers.append("EXPLORER_NATIVE_BALANCE_MISMATCH")
    bot_blockers.extend(x["sell_tx"] for x in bot_unmatched)
    bot_unmatched_transfer_outs=[x for x in unmatched_transfer_outs if x["contract"] in bot_buy_contracts]
    bot_blockers.extend(x["tx"] for x in bot_unmatched_transfer_outs)
    bot_blockers=sorted(set(bot_blockers))
    best=max(bot_closed_trades,key=lambda x:Decimal(x["net_pnl_sda"])) if bot_closed_trades else None
    worst=min(bot_closed_trades,key=lambda x:Decimal(x["net_pnl_sda"])) if bot_closed_trades else None
    bot_stats={"open_positions_count":len(bot_open_positions),"confirmed_buys_count":len(bot_buy_records),
        "matched_sells_count":len(bot_closed_trades),"wins":len(bot_wins),"losses":len(bot_losses),
        "win_rate_pct":str(Decimal(len(bot_wins))*100/Decimal(len(bot_net_values))) if bot_net_values else None,
        "average_trade_sda":str(sum(bot_net_values,Decimal(0))/len(bot_net_values)) if bot_net_values else None,
        "average_win_sda":str(sum(bot_wins,Decimal(0))/len(bot_wins)) if bot_wins else None,
        "average_loss_sda":str(sum(bot_losses,Decimal(0))/len(bot_losses)) if bot_losses else None,
        "best_trade":({"symbol":best.get("token"),"net_pnl_sda":best.get("net_pnl_sda"),
                       "sell_tx":best.get("sell_tx"),"timestamp":best.get("timestamp")} if best else None),
        "worst_trade":({"symbol":worst.get("token"),"net_pnl_sda":worst.get("net_pnl_sda"),
                        "sell_tx":worst.get("sell_tx"),"timestamp":worst.get("timestamp")} if worst else None)}
    excluded_external_sells=[x for x in unmatched if x not in bot_unmatched]
    bot_wallet_balances_verified=verify_bot_wallet_balances(
        holdmap,bot_open_positions,bot_active_contracts)
    bot_portfolio_lower_bound=bool(wsda_balance_verified and bot_wallet_balances_verified
                                   and not bot_blockers)
    bot_sell_quote_coverage_count=sum(x.get("executable_sell_quote_status")=="VERIFIED" for x in bot_open_positions)
    bot_sell_quote_total_count=len(bot_open_positions)
    bot_executable_sell_value=native_sda+wsda_value_for_portfolio+sum(
        (Decimal(str(x["executable_sell_value_sda"])) for x in bot_open_positions
         if x.get("executable_sell_value_sda") is not None),Decimal(0))
    bot_executable_sell_value_lower_bound=bool(wsda_balance_verified and bot_wallet_balances_verified
                                               and not bot_blockers)
    bot_state={"schema_version":1,"generated_at":evidence["meta"]["retrieved_at"],
        "wallet":WALLET,"chain_id":CHAIN,"source":"blockchain_raw.json / confirmed router transactions / FIFO",
        "raw_evidence_sha256":raw_sha,"blockchain_range":report["blockchain_range"],
        "pagination":evidence["meta"]["pagination"],"pagination_exhausted":True,
        "bot_reconciliation_status":"COMPLETE" if not bot_blockers else "INCOMPLETE",
        "bot_unresolved_transactions":bot_blockers,
        "realized_pnl_sda":str(bot_realized),"open_pnl_sda":str(bot_open_pnl) if bot_open_pnl is not None else None,
        "total_pnl_sda":str(bot_total) if bot_total is not None else None,
        "open_positions":bot_open_positions,"buy_transactions":bot_buy_records,
        "external_transfer_outs":[x for x in transfer_outs if x["contract"] in bot_buy_contracts],
        "unmatched_transfer_outs":bot_unmatched_transfer_outs,
        "sell_transactions":[{"tx":x.get("sell_tx"),"at":x.get("timestamp"),"symbol":x.get("token"),
            "contract":x.get("contract"),"quantity":x.get("quantity_sold"),"proceeds_sda":x.get("sell_proceeds_sda"),
            "cost_basis_sda":x.get("buy_cost_sda"),"gross_pnl_sda":x.get("gross_pnl_sda"),
            "gas_sda":x.get("gas_sda"),"net_pnl_sda":x.get("net_pnl_sda"),"buy_tx":x.get("buy_tx")}
            for x in bot_closed_trades],"statistics":bot_stats,
        "wallet_value_sda":str(wallet_value_partial),"wallet_value_complete":wallet_value_complete,
        "wallet_value_lower_bound":wallet_value_lower_bound,
        "wallet_value_method":"PINETSWAP_1_SDA_BUY_SIDE_SPOT_MARK",
        "wallet_executable_sell_value_partial_sda":str(wallet_executable_sell_value_partial),
        "wallet_executable_sell_value_lower_bound":wallet_value_lower_bound,
        "wallet_executable_sell_value_complete":wallet_executable_sell_value_complete,
        "bot_portfolio_value_sda":str(bot_portfolio_value),
        "bot_portfolio_value_complete":bot_portfolio_complete,
        "bot_portfolio_value_lower_bound":bot_portfolio_lower_bound,
        "bot_executable_sell_value_sda":str(bot_executable_sell_value),
        "bot_executable_sell_value_lower_bound":bot_executable_sell_value_lower_bound,
        "bot_executable_sell_value_complete":bool(bot_executable_sell_value_lower_bound
            and bot_sell_quote_coverage_count==bot_sell_quote_total_count),
        "bot_sell_quote_coverage_count":bot_sell_quote_coverage_count,
        "bot_sell_quote_total_count":bot_sell_quote_total_count,
        "native_balance_sda":str(native_sda),
        "wallet_valuation":{"valuation_method":"PINETSWAP_1_SDA_BUY_SIDE_SPOT_MARK",
            "valued_assets_count":sum(x.get("valuation_status")=="VERIFIED" for x in wallet_assets),
            "indicative_valued_assets_count":sum(
                x.get("balance_verified") is True and x.get("decimals_verified") is True
                and (x.get("user_zero_value_classified") is True or x.get("spot_mark_value_sda") is not None)
                for x in wallet_assets),
            "zero_value_user_classified_count":sum(
                x.get("valuation_status")=="ZERO_VALUE_USER_CLASSIFIED" for x in wallet_assets),
            "zero_value_user_classified_assets":[x for x in wallet_assets
                if x.get("valuation_status")=="ZERO_VALUE_USER_CLASSIFIED"],
            "total_assets_count":len(priced),"unpriced_assets":unpriced,
            "executable_sell_quote_unavailable_assets":sell_quote_unavailable,
            "executable_sell_quote_coverage_count":sum(
                x.get("executable_sell_quote_status")=="VERIFIED" for x in wallet_assets if x.get("category")!="WSDA"),
            "executable_sell_quote_total_count":sum(x.get("category")!="WSDA" for x in wallet_assets),
            "executable_sell_value_partial_sda":str(wallet_executable_sell_value_partial),
            "executable_sell_value_complete":wallet_executable_sell_value_complete,
            "balance_verified_count":sum(x.get("balance_verified") is True for x in priced),
            "decimals_verified_count":sum(x.get("decimals_verified") is True for x in priced),
            "wallet_assets":wallet_assets},
        # Keep the consumer's strict validation contract in the published
        # BOT snapshot as well as in the richer report. These are evidence-
        # derived values, not permissive defaults.
        "validation":{"all_pagination_exhausted":True,
            "detail_fetch_errors":errors,"log_fetch_errors":log_errors,
            "router_evidence_verified":not log_errors and len(logs)==len(router_hashes),
            "cash_reconciliation_zero":abs(cash_delta)<=Decimal("0.00000001"),
            "native_balance_index_verified":explorer_native_balance_matches,
            "native_balance_index_lag_zero":not native_index_lag_detected,
            "native_balance_index_block":native_index_block,
            "ledger_loaded":ledger is not None,
            "open_positions_valued":bot_open_complete,
            "native_balance_verified":explorer_native_balance_matches and not native_index_lag_detected,
            "wallet_value_complete":wallet_value_complete,
            "wallet_balances_verified":all(x.get("balance_verified") is True and x.get("decimals_verified") is True for x in priced),
            "bot_wallet_balances_verified":bot_wallet_balances_verified,
            "unmatched_sell_count":len(bot_unmatched)},
        "excluded_external_activity":{"unmatched_sells":excluded_external_sells,
            "unknown_basis_assets":[{"symbol":x.get("symbol"),"contract":x.get("contract")} for x in external_assets]},
        "method":{"lot_matching":"FIFO","bot_buy_rule":"successful wallet-funded router BUY; PINE additionally requires exact REAL ledger BUY hash",
            "bot_sell_rule":"successful SELL fully matched to confirmed bot BUY FIFO basis",
            "dust_threshold_token_quantity":str(DUST_TOKEN_QUANTITY),
            "external_receipts":"excluded from BOT performance without verified router BUY cost basis",
            "wallet_value":"native SDA + WSDA + full-balance executable SELL quotes for all verified token balances; external assets included separately",
            "bot_portfolio_value":"native SDA + WSDA + pro-rata full-balance SELL quotes for verified BOT open positions"}}
    report["bot_reconciliation_status"]=bot_state["bot_reconciliation_status"]
    report["bot_unresolved_transactions"]=bot_blockers
    report["bot_buy_transactions"]=bot_buy_records
    report["bot_realized_pnl_sda"]=bot_state["realized_pnl_sda"]
    report["bot_buy_transactions"]=bot_buy_records
    report["bot_realized_pnl_sda"]=bot_state["realized_pnl_sda"]
    report["bot_realized_pnl_net_sda"]=bot_state["realized_pnl_sda"]
    report["bot_open_pnl_sda"]=bot_state["open_pnl_sda"]
    report["bot_total_pnl_sda"]=bot_state["total_pnl_sda"]
    report["bot_open_positions_count"]=bot_stats["open_positions_count"]
    dump("real_accounting_report.json",report)
    dump("closed_trades.json",closed)
    dump("ledger_comparison.json",{"discrepancies":discrepancies,"ledger_updated_at":(ledger or {}).get("updated_at") if ledger else None})
    dump("candidate_accounting_state.json",bot_state)
    print(json.dumps({"run_wallet":WALLET,"pages":evidence["meta"]["pagination"],"counts":report["counts"],
        "range":report["blockchain_range"],"realized_gross_sda":str(realized_gross),
        "realized_net_sda":str(realized_net),"open_cost_basis_sda":str(open_cost),
        "open_market_value_sda":report["open_market_value_sda"],"open_pnl_sda":report["open_pnl_sda"],
        "total_pnl_sda":report["total_pnl_sda"],"native_balance_sda":str(native_sda),
        "cash_reconciliation_delta_sda":str(cash_delta),"wallet_value_sda":str(wallet_value_partial),
        "wallet_value_complete":wallet_value_complete,"unmatched_sells":unmatched,
        "unpriced_assets":unpriced,"ledger_discrepancies":discrepancies,
        "reconciliation_status":report["reconciliation_status"],"unresolved":blockers},indent=2,default=str),flush=True)

if __name__=="__main__":
    main()
