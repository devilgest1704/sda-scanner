import json
import os
import math
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests

from tools.market_history_integrity import append_transaction, compact_history
from tools.market_source_http import SupabaseSourceError, fetch_rows
from tools.worker_code_pin import sell_protection_text
from tools.timestamp_freshness import parse_utc_timestamp, age_seconds


# ============================================================
# CONFIG
# ============================================================

SUPABASE_URL = (
    "https://uhrsigapvhlpudafxqfg.supabase.co"
    "/rest/v1/token_transactions"
)

# Same working publishable key used by whale_scanner.py
SUPABASE_KEY = "sb_publishable_fL6m94CTRdZESg1licW9Qw_BuLIkm1Z"

MARKET_DATA_FILE = "market_data.json"
METADATA_FILE = "token_metadata.json"
SOURCE_STATE_FILE = "market_source_state.json"

# Keep substantially more history so the technical-analysis layer has
# enough candles for RSI/EMA/MACD/ATR and multi-timeframe trend detection.
# This does NOT change BUY/SELL logic; it only improves the available data.
FETCH_LIMIT = 5000
MAX_HISTORY_POINTS = 5000
MIN_RECENT_VOLUME_SDA = 250
MIN_RECENT_TRADES = 2
SUPABASE_RETRIES = int(os.environ.get("MARKET_SUPABASE_RETRIES", "3"))
SUPABASE_RETRY_BASE_SECONDS = float(os.environ.get("MARKET_SUPABASE_RETRY_BASE_SECONDS", "5"))
SOURCE_ALERT_INTERVAL_SECONDS = 3600
MAX_SOURCE_TRADE_AGE_SECONDS = 900

HEADERS = {
    "apikey": SUPABASE_KEY,
    "accept-profile": "public",
}


def _read_source_state():
    try:
        value = json.loads(Path(SOURCE_STATE_FILE).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_source_state(state):
    path = Path(SOURCE_STATE_FILE)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _record_source_unavailable(error, now=None):
    state = _read_source_state()
    now = now or now_utc()
    stamp = now.isoformat()
    try:
        last_alert = datetime.fromisoformat(str(state.get("last_alert_at")).replace("Z", "+00:00"))
        if last_alert.tzinfo is None:
            last_alert = last_alert.replace(tzinfo=timezone.utc)
        should_alert = (now - last_alert.astimezone(timezone.utc)).total_seconds() >= SOURCE_ALERT_INTERVAL_SECONDS
    except (TypeError, ValueError):
        should_alert = True
    state.update({
        "source_health": "SOURCE_UNAVAILABLE",
        "last_attempt_at": stamp,
        "failure_count": int(state.get("failure_count", 0) or 0) + 1,
        "last_error": str(error) if isinstance(error, SupabaseSourceError) else type(error).__name__,
        "last_error_http_status": getattr(error, "status_code", None),
        "last_error_diagnostic": getattr(error, "diagnostic", None),
    })
    if should_alert:
        state["last_alert_at"] = stamp
    _write_source_state(state)
    return state, should_alert


def _record_source_recovered(now=None, latest_transaction_at=None, api_fetch_at=None, market_observation_at=None):
    state = _read_source_state()
    recovered = state.get("source_health") == "SOURCE_UNAVAILABLE"
    stamp = (now or now_utc()).isoformat()
    api_stamp = (api_fetch_at or now or now_utc()).isoformat()
    observation_stamp = (market_observation_at.isoformat()
                         if market_observation_at else state.get("last_market_observation_at"))
    previous_transaction = parse_timestamp(state.get("last_onchain_transaction_at"))
    incoming_transaction = parse_timestamp(latest_transaction_at)
    transaction_candidates = [stamp for stamp in (previous_transaction, incoming_transaction)
                              if stamp is not None]
    latest_transaction_at = (max(transaction_candidates).isoformat()
                             if transaction_candidates else None)
    state.update({
        "source_health": "HEALTHY",
        "updated_at": stamp,
        "last_attempt_at": stamp,
        "last_successful_api_fetch_at": api_stamp,
        "last_market_observation_at": observation_stamp,
        "last_successful_market_at": observation_stamp,
        "last_onchain_transaction_at": latest_transaction_at,
        "failure_count": 0,
        "last_error": None,
        "last_error_http_status": None,
        "last_error_diagnostic": None,
    })
    _write_source_state(state)
    return recovered


def _send_market_alert(text):
    token = os.environ.get("TELEGRAM_TOKEN")
    chat_id = os.environ.get("CHAT_ID")
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=(2, 8),
        )
    except Exception as exc:
        print(f"Market source alert failed: {type(exc).__name__}")


# ============================================================
# FILE HELPERS
# ============================================================

def load_metadata():
    if not Path(METADATA_FILE).exists():
        return {}
    try:
        with open(METADATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def token_label(address, metadata):
    item = metadata.get(str(address).lower(), {}) or metadata.get(str(address), {})
    symbol = item.get("symbol") if isinstance(item, dict) else None
    return f"{symbol}/SDA" if symbol else f"{str(address)[:12]}.../SDA"


def resolve_symbol(address, metadata):
    key = str(address).lower()
    current = metadata.get(key, {})
    if isinstance(current, dict) and current.get("symbol"):
        return current.get("symbol")
    try:
        url = f"https://ledger.sidrachain.com/api/v2/tokens/{address}"
        response = requests.get(url, timeout=10)
        if response.status_code == 200:
            data = response.json()
            symbol = data.get("symbol") if isinstance(data, dict) else None
            if symbol:
                metadata[key] = {
                    "name": data.get("name"),
                    "symbol": symbol,
                    "decimals": data.get("decimals"),
                    "source": "blockscout",
                    "address": address,
                }
                return symbol
    except Exception:
        pass
    return None


def load_market_data():
    if not Path(MARKET_DATA_FILE).exists():
        return {"updated_at": None, "tokens": {}}

    try:
        with open(MARKET_DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        if not isinstance(data, dict):
            return {"updated_at": None, "tokens": {}}

        if not isinstance(data.get("tokens"), dict):
            data["tokens"] = {}

        return data

    except Exception:
        return {"updated_at": None, "tokens": {}}


def save_market_data(data):
    tmp_file = MARKET_DATA_FILE + ".tmp"

    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    os.replace(tmp_file, MARKET_DATA_FILE)


# ============================================================
# TIME HELPERS
# ============================================================

def parse_timestamp(value):
    return parse_utc_timestamp(value)


def now_utc():
    return datetime.now(timezone.utc)


# ============================================================
# SUPABASE
# ============================================================

def fetch_transactions():
    params = {
        "select": (
            "id,"
            "tx_hash,"
            "token_address,"
            "price_in_sda,"
            "volume_in_sda,"
            "tx_timestamp,"
            "tx_type"
        ),
        "order": "tx_timestamp.desc",
        "limit": FETCH_LIMIT,
    }

    return fetch_rows(SUPABASE_URL, HEADERS, params, retries=SUPABASE_RETRIES,
                      base_delay=SUPABASE_RETRY_BASE_SECONDS,
                      previous=_read_source_state().get("last_error_diagnostic"))


# ============================================================
# TRANSACTION NORMALIZATION
# ============================================================

def normalize_transaction(tx):
    try:
        token = tx.get("token_address")
        if not token:
            return None

        price = float(tx.get("price_in_sda") or 0)
        volume = float(tx.get("volume_in_sda") or 0)
        timestamp = parse_timestamp(tx.get("tx_timestamp"))
        tx_type = str(tx.get("tx_type") or "").lower()

        if (not math.isfinite(price) or not math.isfinite(volume) or price <= 0
                or volume < 0 or timestamp is None or age_seconds(timestamp) is None):
            return None

        if tx_type not in ("buy", "sell"):
            return None

        return {
            "hash": tx.get("tx_hash"),
            "price": price,
            "volume": volume,
            "timestamp": timestamp.isoformat(),
            "type": tx_type,
        }

    except Exception:
        return None


# ============================================================
# HISTORY
# ============================================================

def add_transaction(token_data, tx, known_hashes=None):
    history = token_data.setdefault("transactions", [])
    if known_hashes is None:
        # Compatibility with individual callers; production supplies a cached
        # index and avoids an O(history size) scan for each fetched transaction.
        _, known_hashes, _ = compact_history(history, MAX_HISTORY_POINTS)
    return append_transaction(history, tx, known_hashes)


def get_transactions_in_window(history, current_time, minutes):
    cutoff = current_time - timedelta(minutes=minutes)
    result = []

    for tx in history:
        timestamp = parse_timestamp(tx.get("timestamp"))
        if timestamp is not None and cutoff < timestamp <= current_time:
            result.append(tx)

    return result


# ============================================================
# MARKET CALCULATIONS
# ============================================================

def calculate_window(history, current_time, minutes):
    transactions = get_transactions_in_window(
        history, current_time, minutes
    )

    buy_volume = 0.0
    sell_volume = 0.0
    buy_count = 0
    sell_count = 0

    for tx in transactions:
        volume = float(tx.get("volume", 0))

        if tx.get("type") == "buy":
            buy_volume += volume
            buy_count += 1
        elif tx.get("type") == "sell":
            sell_volume += volume
            sell_count += 1

    total_volume = buy_volume + sell_volume
    net_flow = buy_volume - sell_volume

    if sell_volume > 0:
        ratio = buy_volume / sell_volume
    elif buy_volume > 0:
        ratio = buy_volume
    else:
        ratio = 0.0

    return {
        "transactions": len(transactions),
        "buy_volume": buy_volume,
        "sell_volume": sell_volume,
        "total_volume": total_volume,
        "buy_count": buy_count,
        "sell_count": sell_count,
        "net_flow": net_flow,
        "buy_sell_ratio": ratio,
    }


def find_price_before(history, current_time, minutes):
    target = current_time - timedelta(minutes=minutes)

    best = None
    best_difference = None

    for tx in history:
        timestamp = parse_timestamp(tx.get("timestamp"))
        if timestamp is None or timestamp > target:
            continue

        difference = (target - timestamp).total_seconds()

        if best_difference is None or difference < best_difference:
            best = tx
            best_difference = difference

    return best


def calculate_price_change(history, current_price, current_time, minutes):
    previous = find_price_before(
        history, current_time, minutes
    )

    if previous is None:
        return None

    old_price = float(previous.get("price", 0))

    if old_price <= 0:
        return None

    return ((current_price - old_price) / old_price) * 100.0


def analyze_token(token_data):
    history = token_data.get("transactions", [])

    if not history:
        return None

    history.sort(key=lambda x: x.get("timestamp", ""))

    current_time = now_utc()
    # Do not use future-dated trades as the current price.
    eligible = [tx for tx in history
                if (ts := parse_timestamp(tx.get("timestamp"))) is not None
                and ts <= current_time]
    if not eligible:
        return None
    latest = eligible[-1]
    current_price = float(latest.get("price", 0))
    if current_price <= 0:
        return None

    window_15m = calculate_window(history, current_time, 15)
    window_30m = calculate_window(history, current_time, 30)
    window_1h = calculate_window(history, current_time, 60)
    window_4h = calculate_window(history, current_time, 240)

    change_15m = calculate_price_change(
        history, current_price, current_time, 15
    )
    change_30m = calculate_price_change(
        history, current_price, current_time, 30
    )
    change_1h = calculate_price_change(
        history, current_price, current_time, 60
    )
    change_4h = calculate_price_change(
        history, current_price, current_time, 240
    )

    # Compare current 15m volume with the preceding 15m.
    previous_15m = get_transactions_in_window(
        history,
        current_time - timedelta(minutes=15),
        15,
    )

    previous_15m_volume = sum(
        float(tx.get("volume", 0))
        for tx in previous_15m
    )

    current_15m_volume = window_15m["total_volume"]

    if previous_15m_volume > 0:
        volume_change = (
            (current_15m_volume - previous_15m_volume)
            / previous_15m_volume
        ) * 100.0
    else:
        volume_change = None

    return {
        "price_in_sda": current_price,
        "last_transaction": latest.get("timestamp"),
        # Active means at least 250 SDA traded during the last hour.
        # Trade count is intentionally NOT part of the activity filter.
        "active": window_1h["total_volume"] >= MIN_RECENT_VOLUME_SDA,
        "momentum": {
            "15m_pct": change_15m,
            "30m_pct": change_30m,
            "1h_pct": change_1h,
            "4h_pct": change_4h,
        },
        "flow": {
            "15m": window_15m,
            "30m": window_30m,
            "1h": window_1h,
            "4h": window_4h,
        },
        "volume_acceleration_15m_pct": volume_change,
        "history_points": len(history),
    }


# ============================================================
# TELEGRAM
# ============================================================

# Scanner data must not send its own Telegram messages.
# The dashboard layer owns all Telegram output.
def send_telegram(text):
    print(text)


# ============================================================
# MAIN
# ============================================================

try:
    print("📈 MARKET SCANNER START")

    transactions = fetch_transactions()
    observed_at = now_utc()
    normalized = [(raw.get("token_address"), normalize_transaction(raw)) for raw in transactions]
    valid_transactions = [tx for _, tx in normalized if tx and tx.get("hash")]
    if transactions and not valid_transactions:
        raise SupabaseSourceError("Supabase feed contains no valid timestamped transactions")
    latest_transaction_times = [parse_timestamp(tx["timestamp"]) for tx in valid_transactions]
    latest_transaction_times = [stamp for stamp in latest_transaction_times if stamp is not None]
    latest_transaction_at = max(latest_transaction_times).isoformat() if latest_transaction_times else None
    fresh_transactions = [
        tx for tx in valid_transactions
        if (age := age_seconds(tx["timestamp"], now=observed_at)) is not None
        and age <= MAX_SOURCE_TRADE_AGE_SECONDS
    ]
    if not fresh_transactions:
        # A successful API response with no recent on-chain activity is not a
        # provider outage. Keep the last observed market snapshot unchanged;
        # individual token BUY freshness still fails closed at the 300s gate.
        if _record_source_recovered(now=observed_at, latest_transaction_at=latest_transaction_at,
                                    api_fetch_at=observed_at, market_observation_at=None):
            _send_market_alert("✅ Market source recovered")
        print(f"Market API healthy; no recent on-chain transactions ({len(valid_transactions)} valid rows). Preserving market snapshot.")
        raise SystemExit(0)
    print(f"Loaded transactions: {len(transactions)}")

    metadata = load_metadata()
    market_data = load_market_data()
    tokens = market_data.setdefault("tokens", {})

    # Repair legacy hash replays before either V30 market analysis or V32
    # research sees them. Full retained-history identity checks also prevent
    # the same >200-old event from being appended on every fetch.
    history_hashes = {}
    repaired_replays = 0
    for address, token_data in tokens.items():
        clean, known, removed = compact_history(
            token_data.get("transactions", []), MAX_HISTORY_POINTS
        )
        token_data["transactions"] = clean
        history_hashes[address] = known
        repaired_replays += removed
    print(f"MARKET HISTORY INTEGRITY: removed={repaired_replays} historical hash replays")

    new_transactions = 0

    for token_address, tx in normalized:
        if tx is None:
            continue
        if not token_address:
            continue

        if token_address not in tokens:
            tokens[token_address] = {"transactions": []}

        if add_transaction(tokens[token_address], tx,
                           history_hashes.setdefault(token_address, set())):
            new_transactions += 1

    analyzed_tokens = {}

    for token_address, token_data in tokens.items():
        analysis = analyze_token(token_data)

        if analysis is not None:
            analyzed_tokens[token_address] = analysis

    # Persist the latest analysis alongside the transaction history.
    for token_address, analysis in analyzed_tokens.items():
        if token_address in tokens:
            tokens[token_address]["analysis"] = analysis

    # Trim stored history after analysis.
    for token_address, token_data in tokens.items():
        history = token_data.get("transactions", [])
        history.sort(key=lambda x: x.get("timestamp", ""))

        if len(history) > MAX_HISTORY_POINTS:
            token_data["transactions"] = history[-MAX_HISTORY_POINTS:]

    market_observed_at = now_utc().isoformat()
    market_data["updated_at"] = market_observed_at
    market_data["last_market_observation_at"] = market_observed_at
    market_data["last_successful_api_fetch_at"] = observed_at.isoformat()
    market_data["last_onchain_transaction_at"] = latest_transaction_at
    market_data["tokens"] = tokens

    save_market_data(market_data)
    if _record_source_recovered(now=datetime.fromisoformat(market_observed_at), latest_transaction_at=latest_transaction_at,
                                api_fetch_at=observed_at,
                                market_observation_at=datetime.fromisoformat(market_observed_at)):
        _send_market_alert("✅ Market source recovered")

    active_tokens = sum(
        1
        for analysis in analyzed_tokens.values()
        if analysis.get("active")
    )

    debug_message = (
        "📈 MARKET DEBUG\n\n"
        f"Loaded transactions: {len(transactions)}\n"
        f"New transactions: {new_transactions}\n"
        f"Tracked tokens: {len(tokens)}\n"
        f"Analyzed tokens: {len(analyzed_tokens)}\n"
        f"Active tokens: {active_tokens}"
    )

    print(debug_message)
    send_telegram(debug_message)

    candidates = []

    for address, analysis in analyzed_tokens.items():
        # MARKET MOMENTUM is a live-market radar: only include tokens
        # that are currently active. Historical/inactive tokens remain
        # stored and analyzed for downstream logic.
        if not analysis.get("active"):
            continue

        one_hour = analysis["momentum"].get("1h_pct")

        if one_hour is None:
            continue

        candidates.append({
            "address": address,
            "analysis": analysis,
            "momentum": one_hour,
        })

    candidates.sort(
        key=lambda x: x["momentum"],
        reverse=True,
    )

    if candidates:
        message = "📈 MARKET MOMENTUM — ACTIVE ONLY\n\n"

        for item in candidates[:10]:
            address = item["address"]
            symbol = resolve_symbol(address, metadata)
            analysis = item["analysis"]
            momentum = analysis["momentum"]
            flow = analysis["flow"]["1h"]

            message += (
                f'{(symbol + "/SDA") if symbol else token_label(address, metadata)}\n'
                f"Price: {analysis['price_in_sda']:.10f} SDA\n"
                f"15m: {momentum['15m_pct']:.2f}%\n"
                f"30m: {momentum['30m_pct']:.2f}%\n"
                f"1h: {momentum['1h_pct']:.2f}%\n"
            )

            if momentum["4h_pct"] is not None:
                message += f"4h: {momentum['4h_pct']:.2f}%\n"

            message += (
                f"1h Buy: {flow['buy_volume']:.0f} SDA\n"
                f"1h Sell: {flow['sell_volume']:.0f} SDA\n"
                f"1h Net: {flow['net_flow']:.0f} SDA\n"
                f"1h Trades: "
                f"{flow['buy_count']}/{flow['sell_count']}\n\n"
            )

        send_telegram(message[:4000])

except Exception as exc:
    print(f"MARKET SOURCE FAILED: {exc if isinstance(exc, SupabaseSourceError) else type(exc).__name__}")
    _, should_alert = _record_source_unavailable(exc)
    if should_alert:
        status = getattr(exc, "status_code", None)
        suffix = f" (HTTP {status})" if status else ""
        _send_market_alert(
            f"⚠️ BUY data degraded\nMarket source unavailable{suffix}\n"
            f"{sell_protection_text()}"
        )
    raise SystemExit(75) from None