"""Concise, read-only Telegram home screen and BUY Scanner.

Presentation only: reuses the REAL accounting view model and the PAPER V30
decision engine. Never prepares, signs or broadcasts a transaction.
"""
from datetime import datetime, timezone
from decimal import Decimal
import math

import real_bot_menu as rb
import real_bot_views
import real_trading_config as cfg
import real_wallet_reconciliation as wallet_reconciliation
import v30_dashboard_patch as v30_view
import v30_pump_hunter as shared_strategy
from tools.paper_quote_quality import MAX_AGE_SECONDS
from tools.timestamp_freshness import parse_utc_timestamp, age_seconds

SCANNER_LIMIT = 5
# Same freshness window the shared signal engine applies to entry data.
SCANNER_STALE_SECONDS = float(v30_view.v30.MAX_ENTRY_DATA_AGE_SEC)
STATUS_ICONS = {"READY": "🟢", "NO SIGNAL": "🟡", "PENDING": "🟡", "BLOCKED": "🔴",
                "DATA STALE": "⚪", "DATA UNAVAILABLE": "⚪", "UNVERIFIED": "⚪", "UNKNOWN": "⚪"}


class ScannerRows(list):
    """Ranked shared-signal rows plus the scanner snapshot timestamp."""
    updated_at = None


def _n(value, default=0.0):
    try:
        return default if value is None else float(value)
    except (TypeError, ValueError):
        return default


def _status(decision):
    if decision.get("real_buy_ready") is True:
        return "BUY"
    return "WATCH" if str(decision.get("pump_phase") or "NO") == "WATCH" else "NO"


def _symbol(dashboard, address, meta):
    item = meta.get(str(address).lower()) if isinstance(meta, dict) else None
    if isinstance(item, dict) and item.get("symbol"):
        return str(item["symbol"])
    try:
        return str(dashboard.engine.lbl(address, meta)).split("/")[0]
    except Exception:
        return str(address)[:10]


def scanner_candidates(dashboard):
    """Rank market candidates using shared scoring and REAL-owned history only."""
    md = v30_view._merged_market(dashboard, dashboard.load("market_data.json", {"tokens": {}}))
    meta = dashboard.load("token_metadata.json", {})
    signal_state = dashboard.load("real_buy_signal_state.json", {})
    if not isinstance(signal_state, dict) or signal_state.get("schema_version") != 1:
        signal_state = {"history": {}, "buy_ready": {}}
    ready_map = signal_state.get("buy_ready", {})
    ranked = ScannerRows()
    for address, token_data in (md.get("tokens", {}) or {}).items():
        analysis = v30_view._analysis(token_data)
        if not analysis or _n(analysis.get("price_in_sda")) <= 0:
            continue
        c, score, quality, impulse, phase = shared_strategy.score(
            address, analysis, persist=False, state=signal_state)
        real_signal = ready_map.get(str(address).lower()) if isinstance(ready_map, dict) else None
        ready = isinstance(real_signal, dict) and real_signal.get("ready") is True
        signal_qualifying = (isinstance(real_signal, dict)
                             and (real_signal.get("signal_qualifying") is True or ready))
        decision = {
            "pump_score": score, "pump_quality": quality, "pump_change": impulse,
            "pump_phase": phase, "m15": c.get("m15"), "m1h": c.get("m1"),
            "net_1h": c.get("flow"), "volume_1h": c.get("vol"),
            "trades_1h": c.get("trades"), "buy_ratio": c.get("buy_ratio"),
            "data_age_sec": c.get("data_age_sec"),
            "real_buy_ready": ready,
            "real_buy_reason": real_signal.get("reason") if isinstance(real_signal, dict) else "REAL signal not evaluated",
        }
        ranked.append({"address": str(address).lower(),
                       "symbol": _symbol(dashboard, address, meta),
                       "status": "BUY" if ready else ("WATCH" if phase == "WATCH" else "NO"),
                       "signal_qualifying": signal_qualifying,
                       "real_buy_ready": ready,
                       "real_buy_reason": real_signal.get("reason") if isinstance(real_signal, dict) else None,
                       "decision": decision})
    ranked.sort(key=lambda row: (
        1 if row["status"] == "BUY" else 0,
        _n(row["decision"].get("pump_score")),
        _n(row["decision"].get("pump_change")),
    ), reverse=True)
    ranked.updated_at = md.get("updated_at")
    return ranked

def _counts(rows):
    ready = sum(1 for row in rows if row["status"] == "BUY")
    watch = sum(1 for row in rows if row["status"] == "WATCH")
    return ready, watch


def _scanner_stale(rows, now=None):
    age = age_seconds(rows.updated_at, now=now)
    return age is None or age > SCANNER_STALE_SECONDS


def _sda(value):
    text = f"{value:.2f}"
    return (text[:-3] if text.endswith(".00") else text) + " SDA"


def _held_tokens(positions):
    return {str(k).lower() for k in positions} | {
        str(v.get("token")).lower() for v in positions.values() if isinstance(v, dict) and v.get("token")}


def real_capacity(dashboard):
    """REAL-only admission view from the latest blockchain accounting snapshot."""
    worker = rb._load_worker_status(dashboard) or {}
    try:
        accounting = dashboard.load("real_accounting_state.json", {})
    except Exception:
        return None
    if not isinstance(accounting, dict) or accounting.get("bot_reconciliation_status") != "COMPLETE":
        return None
    validation = accounting.get("validation")
    if not isinstance(validation, dict) or validation.get("router_evidence_verified") is not True:
        return None
    if (not real_bot_views._accounting_is_current(dashboard, accounting)
            or worker.get("lastBlockchainSnapshotGeneratedAt") != accounting.get("generated_at")):
        return None
    sync_stamp = worker.get("lastSuccessfulWalletSync") or accounting.get("generated_at")
    try:
        stamp = datetime.fromisoformat(str(sync_stamp).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return None
        age = (datetime.now(timezone.utc) - stamp.astimezone(timezone.utc)).total_seconds()
        if not 0 <= age <= wallet_reconciliation.MAX_SNAPSHOT_AGE_SECONDS:
            return None
    except (TypeError, ValueError):
        return None
    # Position evidence and BUY admission are deliberately separate.
    # A current, reconciled BOT snapshot can verify the held-position count
    # while degraded wallet-sync health must still fail closed for admission.
    worker_status = rb._status(worker)
    if "STATUS UNKNOWN" in worker_status:
        return None
    admission_verified = worker.get("syncStatus") == "FRESH"
    state = rb._state(dashboard)
    try:
        metadata = dashboard.load("token_metadata.json", {})
    except Exception:
        metadata = {}
    accounting_positions = {}
    deployed = Decimal("0")
    for item in accounting.get("open_positions") or []:
        if not isinstance(item, dict) or not item.get("token"):
            continue
        token = str(item["token"]).lower()
        try:
            cost = Decimal(str(item.get("cost_basis_sda")))
            quantity = Decimal(str(item.get("quantity")))
            if cost <= 0 or quantity <= 0:
                continue
        except Exception:
            continue
        accounting_positions[token] = item
        deployed += cost
    pending = {k: v for k, v in (state.get("pending_buys") or {}).items() if isinstance(v, dict)}
    pending_cost = sum((Decimal(str(v.get("position_sda") or 0)) for v in pending.values()), Decimal("0"))
    deployed += pending_cost
    cap = Decimal(str(worker.get("real_capital_cap_sda") or cfg.TRADING_WALLET_CAPITAL_SDA))
    native = Decimal(str(accounting.get("native_balance_sda") or 0))
    available = max(Decimal("0"), min(cap - deployed, native))
    return {
        "positions": len(accounting_positions), "reserved_positions": len(accounting_positions) + len(pending),
        "pending": len(pending),
        "max_positions": int(worker.get("real_max_open_positions") or cfg.MAX_OPEN_POSITIONS),
        "cap": float(cap), "deployed": float(deployed), "available": float(available),
        "next_buy": float(worker.get("real_buy_size_sda") or cfg.position_sda()),
        "held": set(accounting_positions) | _held_tokens(pending),
        "sync_status": worker.get("syncStatus"),
        "admission_verified": admission_verified,
    }

def real_gate(real, token=None):
    """(state, reason) for a REAL-owned BUY-ready signal."""
    if real is None:
        return "UNVERIFIED", "REAL capacity unavailable"
    if not real.get("admission_verified", False):
        return "UNVERIFIED", "wallet admission evidence degraded"
    if real["pending"]:
        return "UNVERIFIED", "BUY intent in flight"
    token = str(token or "").lower()
    if token and token in real["held"]:
        return "BLOCKED", "Already held"
    if real["reserved_positions"] >= real["max_positions"]:
        return "BLOCKED", "Position limit"
    if (real["deployed"] + real["next_buy"] > real["cap"] + 1e-9
            or real["available"] + 1e-9 < real["next_buy"]):
        return "BLOCKED", "Capital limit"
    return "READY", None


def real_buy_status(rows, real, data_status):
    """(state, reason, best BUY-ready row) for the HOME summary."""
    if data_status == "UNAVAILABLE":
        return "DATA UNAVAILABLE", None, None
    if data_status in (True, "STALE"):
        return "DATA STALE", None, None
    ready = [row for row in rows if row["status"] == "BUY"]
    if real is not None and real["pending"]:
        return "PENDING", "BUY in flight", ready[0] if ready else None
    qualifying = [row for row in rows if row.get("signal_qualifying") is True
                  or row.get("status") == "BUY"]
    if not qualifying:
        return "NO SIGNAL", None, None
    for row in qualifying:
        if row.get("real_buy_ready") is not True and row.get("status") != "BUY":
            gate_state, gate_reason = real_gate(real, row["address"])
            if gate_state != "READY":
                return gate_state, gate_reason, row
            return "BLOCKED", str(row.get("real_buy_reason") or "REAL admission gate"), row
    gates = [(row, real_gate(real, row["address"])) for row in qualifying]
    for row, (state, reason) in gates:
        if state == "READY":
            return state, reason, row
    row, (state, reason) = gates[0]
    return state, reason, row


def _real_lines(real, labelled=True):
    if real is None:
        return ["⚪ REAL capacity: UNVERIFIED"]
    if labelled:
        return [_line("💰 Available", _sda(real["available"])),
                _line("💵 Next BUY", _sda(real["next_buy"]))]
    return [f"Available: {_sda(real['available'])}",
            f"Next BUY: {_sda(real['next_buy'])}"]


def _metrics(decision):
    return f"15m {_n(decision.get('m15')):+.1f}% | Flow {_n(decision.get('net_1h')):+.0f} SDA"


def _scanner_inputs(dashboard):
    rows = scanner_candidates(dashboard)
    signal_state = dashboard.load("real_buy_signal_state.json", {})
    signal_stamp = (parse_utc_timestamp(signal_state.get("updated_at"))
                    if isinstance(signal_state, dict) else None)
    signal_age = age_seconds(signal_stamp) if signal_stamp else None
    signal_valid = (isinstance(signal_state, dict) and signal_state.get("schema_version") == 1
                    and signal_age is not None and signal_age >= 0
                    and isinstance(signal_state.get("buy_ready"), dict))
    signal_health = (str(signal_state.get("market_data_status") or "").upper()
                     if isinstance(signal_state, dict) else "")
    signal_unavailable = not signal_valid or signal_health not in {"OK", "STALE"}
    signal_stale = signal_age is None or signal_age > 5 * 60 or signal_health == "STALE"
    ready_map = signal_state.get("buy_ready", {}) if isinstance(signal_state, dict) else {}
    for row in rows:
        real_signal = ready_map.get(str(row["address"]).lower()) if isinstance(ready_map, dict) else None
        row["real_buy_ready"] = bool(isinstance(real_signal, dict) and real_signal.get("ready") is True)
        row["signal_qualifying"] = bool(isinstance(real_signal, dict)
                                        and (real_signal.get("signal_qualifying") is True
                                             or row["real_buy_ready"]))
        row["real_buy_reason"] = (real_signal.get("reason") if isinstance(real_signal, dict)
                                  else "REAL signal not evaluated")
        row["status"] = "BUY" if row["real_buy_ready"] else ("WATCH" if str(row["decision"].get("pump_phase") or "NO") == "WATCH" else "NO")
        row["decision"]["real_buy_ready"] = row["real_buy_ready"]
        row["decision"]["real_buy_reason"] = row["real_buy_reason"]
    try:
        real = real_capacity(dashboard)
    except Exception as exc:
        print(f"REAL capacity error: {type(exc).__name__}: {exc}")
        real = None
    whale_state = dashboard.load("whale_state.json", {})
    whale_stamp = ((whale_state or {}).get("last_successful_whale_at")
                   or (whale_state or {}).get("updated_at")) if isinstance(whale_state, dict) else None
    whale_rows = ScannerRows()
    whale_rows.updated_at = whale_stamp
    whale_health = (str(whale_state.get("whale_source_health") or "").upper()
                    if isinstance(whale_state, dict) else "")
    whale_unavailable = (not isinstance(whale_state, dict)
                         or whale_health in {"SOURCE_UNAVAILABLE", "UNAVAILABLE", "DEGRADED"})
    whale_stale = _scanner_stale(whale_rows)
    whale_stale = whale_stale or whale_health == "STALE"
    market_state = dashboard.load("market_source_state.json", {})
    market_stamp = ((market_state or {}).get("last_successful_api_fetch_at")
                    or (market_state or {}).get("last_successful_market_at")
                    or (market_state or {}).get("updated_at")) if isinstance(market_state, dict) else None
    market_rows = ScannerRows()
    market_rows.updated_at = market_stamp
    worker = rb._load_worker_status(dashboard) or {}
    worker_sources = worker.get("data_source_health")
    source_health = (worker.get("market_source_health")
                     or (worker_sources.get("market") if isinstance(worker_sources, dict) else None))
    market_health = (str(market_state.get("source_health") or "").upper()
                     if isinstance(market_state, dict) else "")
    worker_market_health = str(source_health or "").upper()
    unavailable_health = {"SOURCE_UNAVAILABLE", "UNAVAILABLE", "DEGRADED"}
    market_unavailable = (not isinstance(market_state, dict)
                          or market_health in unavailable_health
                          or worker_market_health in unavailable_health)
    market_stale = (_scanner_stale(market_rows)
                    or market_health == "STALE" or worker_market_health == "STALE")
    fresh_quotes = sum(
        1 for row in rows
        if isinstance(row.get("decision"), dict)
        and isinstance(row["decision"].get("data_age_sec"), (int, float))
        and not isinstance(row["decision"].get("data_age_sec"), bool)
        and math.isfinite(row["decision"]["data_age_sec"])
        and 0 <= row["decision"]["data_age_sec"] <= MAX_AGE_SECONDS
    )
    if signal_unavailable or whale_unavailable or market_unavailable:
        buy_data = "UNAVAILABLE"
    elif signal_stale or whale_stale or market_stale:
        buy_data = "STALE"
    else:
        # A successful fetch/scanner cycle is not proof of recent trading.
        # Per-token transaction/quote age remains enforced by the BUY gate;
        # zero fresh candidates means NO SIGNAL, not a stale API source.
        buy_data = "FRESH"
    market_source = "DEGRADED" if market_unavailable or market_stale else "HEALTHY"
    buy_signal = "QUALIFYING" if any(row.get("signal_qualifying") is True
                                      or row.get("status") == "BUY" for row in rows) else "NO QUALIFYING SIGNAL"

    accounting = dashboard.load("real_accounting_state.json", {})
    sync_health = dashboard.load("real_accounting_sync_health.json", {})
    validation = accounting.get("validation") if isinstance(accounting, dict) else None
    if (not isinstance(accounting, dict)
            or accounting.get("bot_reconciliation_status") != "COMPLETE"
            or not isinstance(validation, dict)
            or validation.get("router_evidence_verified") is not True):
        bot_accounting = "INCOMPLETE"
    else:
        current, _reason = real_bot_views.real_accounting_health.sync_health(
            accounting, sync_health, datetime.now(timezone.utc),
            wallet_reconciliation.MAX_SNAPSHOT_AGE_SECONDS)
        bot_accounting = "CURRENT" if current else "STALE"

    wallet_status = "COMPLETE" if isinstance(accounting, dict) and accounting.get("wallet_value_complete") is True else "PARTIAL"
    wallet_valuation = accounting.get("wallet_valuation", {}) if isinstance(accounting, dict) else {}
    unpriced = wallet_valuation.get("unpriced_assets", []) if isinstance(wallet_valuation, dict) else []
    unpriced_names = sorted({
        str(item.get("token") or item.get("contract") or "UNKNOWN")
        for item in unpriced if isinstance(item, dict)
    })

    worker_count = worker.get("real_positions_total")
    worker_limit = worker.get("real_max_open_positions")
    if real is not None:
        positions = f"{real['positions']}/{real['max_positions']} (verified)"
        if not real.get("admission_verified", False):
            admission = "UNVERIFIED"
            capacity_detail = "position count verified; wallet admission evidence degraded"
        elif real["reserved_positions"] >= real["max_positions"]:
            admission = "POSITION LIMIT"
        elif real["pending"]:
            admission = "UNVERIFIED (BUY INTENT PENDING)"
        elif (real["deployed"] + real["next_buy"] > real["cap"] + 1e-9
              or real["available"] + 1e-9 < real["next_buy"]):
            admission = "CAPITAL LIMIT"
        else:
            admission = "AVAILABLE"
        if real.get("admission_verified", False):
            capacity_detail = (
                f"deployed {_sda(real['deployed'])}/{_sda(real['cap'])}; "
                f"available {_sda(real['available'])}; next BUY {_sda(real['next_buy'])}; "
                f"pending {real['pending']}"
            )
    else:
        positions = (f"{worker_count}/{worker_limit} (unverified)"
                     if isinstance(worker_count, int) and isinstance(worker_limit, int)
                     else "UNVERIFIED")
        admission = "UNVERIFIED"
        capacity_detail = "capacity evidence unavailable"

    sync_stamp_value = worker.get("lastSuccessfulWalletSync")
    try:
        sync_stamp = datetime.fromisoformat(str(sync_stamp_value).replace("Z", "+00:00"))
        if sync_stamp.tzinfo is None:
            wallet_sync = "UNVERIFIED"
        else:
            sync_age = (datetime.now(timezone.utc) - sync_stamp.astimezone(timezone.utc)).total_seconds()
            wallet_sync = ("FRESH" if worker.get("syncStatus") == "FRESH"
                           and 0 <= sync_age <= wallet_reconciliation.MAX_SNAPSHOT_AGE_SECONDS
                           else "STALE")
    except (TypeError, ValueError):
        wallet_sync = "UNVERIFIED"

    sell_flag = worker.get("real_sell_protection")
    sell_stamp_value = worker.get("last_real_sell_evaluation_at")
    try:
        sell_stamp = datetime.fromisoformat(str(sell_stamp_value).replace("Z", "+00:00"))
        if sell_stamp.tzinfo is None:
            sell_status = "UNVERIFIED"
        else:
            sell_age = (datetime.now(timezone.utc) - sell_stamp.astimezone(timezone.utc)).total_seconds()
            sell_counts_match = (not isinstance(worker.get("real_positions_total"), int)
                                 or worker.get("real_positions_evaluated") == worker.get("real_positions_total"))
            sell_status = ("ACTIVE" if sell_flag == "ACTIVE"
                           and 0 <= sell_age <= SCANNER_STALE_SECONDS and sell_counts_match
                           and worker.get("code_integrity") == "OK"
                           else "UNVERIFIED")
    except (TypeError, ValueError):
        sell_status = "UNVERIFIED"
    if sell_flag in {"DEGRADED", "FAILED"} or "CRITICAL FAILURE" in str(worker.get("worker_health") or ""):
        sell_status = "DEGRADED"

    return rows, real, {
        "market_source": market_source,
        "buy_data": buy_data,
        "buy_signal": buy_signal,
        "fresh_quotes": fresh_quotes,
        "quote_count": len(rows),
        "positions": positions,
        "admission": admission,
        "capacity_detail": capacity_detail,
        "wallet_sync": wallet_sync,
        "bot_accounting": bot_accounting,
        "full_wallet": wallet_status,
        "unpriced_names": unpriced_names,
        "native_sda": accounting.get("native_balance_sda") if isinstance(accounting, dict) else None,
        "real_sell": sell_status,
        "real_sell_evaluated": worker.get("real_positions_evaluated"),
    }


def _scanner_diagnostic_lines(diagnostics):
    unpriced = ", ".join(diagnostics["unpriced_names"]) or "none"
    return [
        f"Market source: {diagnostics['market_source']}",
        f"BUY data: {diagnostics['buy_data']} (scanner/API freshness; {diagnostics['fresh_quotes']}/{diagnostics['quote_count']} token quotes within {int(MAX_AGE_SECONDS)}s)",
        f"BUY signal: {diagnostics['buy_signal']}",
        f"REAL capacity: {diagnostics['admission']} | {diagnostics['capacity_detail']}",
        f"REAL admission: {diagnostics['admission']} | {diagnostics['capacity_detail']}",
        f"REAL positions: {diagnostics['positions']}",
        f"Wallet sync: {diagnostics['wallet_sync']} | native SDA: "
        f"{_sda(_n(diagnostics['native_sda'])) if diagnostics['native_sda'] is not None else 'UNVERIFIED'}",
        f"BOT accounting: {diagnostics['bot_accounting']}",
        f"Full wallet: {diagnostics['full_wallet']} | unpriced: {unpriced}",
        f"REAL SELL: {diagnostics['real_sell']} "
        f"({diagnostics['real_sell_evaluated'] if diagnostics['real_sell_evaluated'] is not None else '?'} evaluated)",
    ]


def _home_scanner_lines(dashboard):
    rows, real, diagnostics = _scanner_inputs(dashboard)
    lines = ["", "🔥 REAL BUY SCANNER"]
    lines += _scanner_diagnostic_lines(diagnostics)
    if diagnostics["buy_data"] == "FRESH":
        ready, watch = _counts(rows)
        lines += [_line("🟢 BUY-ready", str(ready)), _line("🟡 WATCH", str(watch))]
    lines += _real_lines(real)
    state, reason, best = real_buy_status(rows, real, diagnostics["buy_data"])
    lines.append(f"{STATUS_ICONS[state]} REAL BUY: {state}")
    if reason and state in {"BLOCKED", "UNVERIFIED"}:
        lines.append(reason)
    if best is not None:
        d = best["decision"]
        lines += [f"🎯 {best['symbol']}  {_n(d.get('pump_score')):.0f}/100",
                  f"   {d.get('pump_phase') or 'NO'} | {_metrics(d)}"]
    return lines


def _line(label, value, width=14):
    return f"{label:<{width}}{value}"


def home_text(dashboard):
    lines = ["🤖 SDA TRADING BOT", ""]
    try:
        data = real_bot_views._get_data(dashboard)
    except Exception as exc:
        print(f"Home REAL data error: {type(exc).__name__}: {exc}")
        data = None
    if not data or data.get("source") == "unavailable":
        lines.append("⚪ REAL Trading data unavailable")
    else:
        status = str(data.get("worker_status") or "")
        if "CRITICAL FAILURE" in status:
            lines.append("🔴 REAL Trading CRITICAL FAILURE")
        elif "BUY DATA DEGRADED" in status:
            lines.append("🟠 REAL Trading BUY DATA DEGRADED")
        elif "LIVE" in status:
            lines.append("🟢 REAL Trading LIVE")
        elif "DRY" in status:
            lines.append("🟡 REAL Trading DRY RUN")
        else:
            lines.append(f"🔴 REAL Trading {status.split(' ', 1)[-1] if status else 'UNKNOWN'}")
        lines.append("")
        def scoped_value(value, complete, lower_bound):
            if value is None:
                return "PARTIAL / UNVERIFIED"
            if complete:
                return f"{value:.2f} SDA"
            if lower_bound:
                return f"≥{value:.2f} SDA (partial)"
            return "PARTIAL / UNVERIFIED"
        full_wallet_text=scoped_value(data.get("full_wallet_value"),data.get("full_wallet_complete"),
                                      data.get("full_wallet_lower_bound"))
        bot_portfolio_text=scoped_value(data.get("portfolio_value"),data.get("portfolio_complete"),
                                        data.get("bot_portfolio_lower_bound"))
        partial = " ⚠" if data.get("total_partial") else ""
        positions_verified="verified" if data.get("real_positions_verified") else "unverified"
        lines += [
            _line("🌐 FULL WALLET", full_wallet_text, 18),
            _line("🤖 BOT PORTFOLIO", bot_portfolio_text, 18),
            _line("📈 BOT PnL", real_bot_views._signed_sda(data.get("total_pnl")) + partial, 18),
            _line("   Unrealized", real_bot_views._signed_sda(data.get("open_pnl")), 18),
            _line("💵 Realized", real_bot_views._signed_sda(data.get("realized_pnl")), 18),
            _line("💵 Native SDA", real_bot_views._fmt(data.get("native_sda")) + " SDA", 18),
            _line("🪙 WSDA", real_bot_views._fmt(data.get("wsda_balance_sda")) + " SDA", 18),
            _line("📦 REAL positions",
                  f"{len(data.get('positions') or [])}/{int(data.get('max_positions') or 10)} ({positions_verified})",18),
            _line("🚫 REAL capacity", data.get("capacity_status") or "UNVERIFIED",18),
            _line("🔴 REAL SELL", data.get("real_sell_status") or "UNVERIFIED",18),
        ]
        lines += [""] + real_bot_views.accounting_status_lines(data)
    try:
        lines += _home_scanner_lines(dashboard)
    except Exception as exc:
        print(f"Home scanner summary error: {type(exc).__name__}: {exc}")
        lines += ["", "🔥 REAL BUY SCANNER", "⚪ Scanner data unavailable"]
    return "\n".join(lines)


def home_keyboard():
    return {"inline_keyboard": [
        [{"text": "🤖 REAL Trading", "callback_data": "REAL_BOT"}],
        [{"text": "🔥 BUY Scanner", "callback_data": "BUY_SCANNER"},
         {"text": "📈 PnL statistika", "callback_data": "REAL_BOT_PNL"}],
        [{"text": "🧪 PAPER", "callback_data": "PAPER"},
         {"text": "🧠 AI Optimizer", "callback_data": "OPTIMIZER"}],
        [{"text": "🔄 Refresh", "callback_data": "HOME_COMPACT_REFRESH"}],
        [{"text": "📊 Full dashboard", "callback_data": "MAIN"}],
    ]}


def buy_scanner_text(dashboard, detail=False):
    rows, real, diagnostics = _scanner_inputs(dashboard)
    lines = ["🔍 REAL BUY SCANNER • DETAIL" if detail else "🔥 REAL BUY SCANNER", ""]
    lines += _scanner_diagnostic_lines(diagnostics) + [""]
    if diagnostics["buy_data"] == "FRESH":
        ready, watch = _counts(rows)
        lines += ["REAL SIGNAL", f"BUY-ready: {ready}", f"WATCH: {watch}", ""]
    state, reason, _best = real_buy_status(rows, real, diagnostics["buy_data"])
    lines += ["REAL"] + _real_lines(real, labelled=False)
    lines.append(f"Status: {state}" + (f" — {reason}" if reason and state in {"BLOCKED", "UNVERIFIED"} else ""))
    lines += ["Production admission: independent REAL state", ""]
    if diagnostics["buy_data"] != "FRESH":
        return "\n".join(lines).rstrip()
    if not rows:
        lines.append("⚪ No market candidates")
    for index, row in enumerate(rows[:SCANNER_LIMIT], 1):
        d = row["decision"]
        label = "🟢 BUY" if row["status"] == "BUY" else row["status"]
        lines.append(f"{index}. {row['symbol']:<6} {label:<5} {_n(d.get('pump_score')):.0f}/100")
        lines.append(f"   {_metrics(d)}")
        if row["status"] == "BUY":
            gate, why = real_gate(real, row["address"])
            lines.append(f"   REAL: {gate}" + (f" — {why.upper()}" if why and gate == "BLOCKED" else ""))
        if detail:
            lines.append(f"   1h {_n(d.get('m1h')):+.1f}% | Vol {_n(d.get('volume_1h')):.0f} | "
                         f"Trades {_n(d.get('trades_1h')):.0f} | Ratio {_n(d.get('buy_ratio')):.2f}x")
            lines.append(f"   Phase {d.get('pump_phase') or 'NO'} | "
                         f"{d.get('real_buy_reason') or 'REAL signal unavailable'}")
    return "\n".join(lines)


def buy_scanner_keyboard(detail=False):
    first = ([{"text": "🔥 BUY Scanner", "callback_data": "BUY_SCANNER"}] if detail
             else [{"text": "🔍 Detail", "callback_data": "BUY_SCANNER_DETAIL"}])
    return {"inline_keyboard": [
        first + [{"text": "🔄 Refresh", "callback_data": "BUY_SCANNER"}],
        [{"text": "⬅️ Back", "callback_data": "MAIN"}],
    ]}


def install(dashboard):
    """Replace the verbose legacy home with the concise home; keep the legacy renderer for debugging."""
    if getattr(dashboard, "_sda_home_installed", False):
        return dashboard
    dashboard.legacy_main_dashboard = getattr(dashboard, "main_dashboard", None)
    dashboard.main_dashboard = lambda: home_text(dashboard)
    dashboard.menu_keyboard = home_keyboard
    dashboard._sda_home_installed = True
    return dashboard
