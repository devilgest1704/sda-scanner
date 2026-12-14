"""MAX HOLD policy and mock-chain execution; tests cannot reach live RPC."""
from datetime import timedelta
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

import real_max_hold as rule
import real_swing_sell_executor as executor
import real_trader as trader
from test_real_sell_p0_fixes import FakeChain, TOKEN

SAVE_STATE = trader.save_state
LOAD_STATE = trader.load_state


class MaxHoldTests(TestCase):
    def setUp(self):
        self.chain = FakeChain(self)
        self.position = self.chain.position()
        self.position["opened_at"] = (self.chain.clock - timedelta(hours=96)).isoformat()
        self.mark = "0.21"
        self.quote = 21 * 10**18
        self.snapshot = self.market_snapshot()
        self.start_patch(executor, "time", side_effect=lambda: self.chain.clock.timestamp())
        self.start_patch(executor.market_prices, "load_market_snapshot", return_value=self.snapshot)
        self.start_patch(trader, "gas_price", return_value=10**9)
        self.start_patch(trader, "native_balance", return_value=10**18)
        self.start_patch(trader, "estimate_gas", return_value=100000)
        self.quote_call = trader.quote_best_live_fee
        self.history()

    def start_patch(self, module, name, **kwargs):
        patcher = patch.object(module, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def market_snapshot(self):
        stamp = self.chain.clock.isoformat()
        return {"updated_at": stamp, "tokens": {TOKEN: {"last_transaction": stamp,
                "momentum": {"15m_pct": 0, "1h_pct": 0, "4h_pct": 0},
                "flow": {key: {"net_flow": 0, "transactions": 5} for key in ("15m", "1h", "4h")}}}}

    def history(self, starting="4.7"):
        price = Decimal("0.2") * (1 + Decimal(starting) / 100)
        start = self.chain.clock.timestamp() - rule.STAGNATION_WINDOW
        self.position[rule.HISTORY_KEY] = [[start + index * 900, str(price), starting] for index in range(96)]

    def evaluate(self, stamp=None):
        return executor.evaluate_position(TOKEN, "TEST", self.mark, stamp or self.chain.clock.isoformat())

    def shadow(self):
        return self.chain.position()[rule.SHADOW_KEY][-1]

    def assert_no_execution(self):
        trader.allowance.assert_not_called()
        self.quote_call.assert_not_called()
        trader.private_account.assert_not_called()
        trader.send_transaction.assert_not_called()
        self.assertFalse(self.chain.sent)

    def assert_hold(self, blocker, stamp=None):
        result = self.evaluate(stamp)
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(self.shadow()["blocker"], blocker)
        self.assertEqual(self.shadow()["decision"], "SHADOW_MAX_HOLD_HOLD" if blocker
                         else "SHADOW_MAX_HOLD_STAGNANT_PROFIT")
        self.assert_no_execution()
        self.assertFalse(self.chain.state["pending_sells"])
        self.assertFalse(self.chain.state["sell_intents"])

    def test_manual_stagnant_profit_is_shadow_only(self):
        self.assert_hold(None)

    def test_bot_stagnant_profit_is_shadow_only(self):
        self.position.pop("source")  # Ordinary BOT lot has a buy_tx.
        self.assert_hold(None)

    def test_month_old_holds(self):
        self.position["opened_at"] = (self.chain.clock - timedelta(days=30)).isoformat()
        self.history("10")
        self.mark = "0.22"
        self.assert_hold(None)
        self.mark = "0.15"
        self.assert_hold("NON_POSITIVE_PNL")

    def confirmed_v2_exit(self, price, quantity, reason):
        self.position["opened_at"] = (self.chain.clock - timedelta(days=30)).isoformat()
        self.chain.auto_mine["swap"] = lambda tx: self.chain.mine_swap(tx, quantity, self.quote)
        self.chain.auto_mine["unwrap"] = self.chain.mine_plain
        self.mark = price
        self.assertEqual(self.evaluate()["status"], "CONFIRMED")
        self.assertEqual(self.chain.trades("SELL")[-1]["sell_reason"], reason)
        self.assertEqual(self.quote_call.call_args.args[4], quantity)

    def test_loss_limit(self):
        self.confirmed_v2_exit("0.10", 100, "STOP_LOSS")

    def test_hard_tp(self):
        self.confirmed_v2_exit("0.30", 100, "HARD_TP")

    def test_partial_only_once(self):
        self.confirmed_v2_exit("0.25", 20, "PROFIT_PARTIAL_25")
        self.assertTrue(self.chain.position()["profit_partial_done"])
        for mock in (self.quote_call, trader.allowance, trader.private_account, trader.send_transaction):
            mock.reset_mock()
        self.chain.sent.clear()
        self.assertEqual(self.evaluate()["action"], "HOLD")
        self.assert_no_execution()
        self.assertEqual(len(self.chain.state["sell_intents"]), 1)

    def test_trailing_reversal(self):
        self.position.update(profit_partial_done=True, trailing_armed=True,
                             highest_price_since_trailing_activation="0.28")
        self.confirmed_v2_exit("0.238", 100, "TRAILING_STOP")

    def test_unresolved_basis_does_not_sell(self):
        self.position.update(cost_basis_status="UNKNOWN")
        self.mark = "0.4"
        self.assertEqual(self.evaluate()["status"], "INVALID_POSITION_BASIS")
        self.assert_no_execution()
        self.assertFalse(self.chain.state["sell_intents"])

    def test_loss_never_passes_max_hold(self):
        self.mark = "0.198"
        self.position["opened_at"] = (self.chain.clock - timedelta(hours=300)).isoformat()
        self.assert_hold("NON_POSITIVE_PNL")

    def test_48_hours_holds(self):
        self.position["opened_at"] = (self.chain.clock - timedelta(hours=48)).isoformat()
        self.assert_hold("MIN_HOLD_NOT_MET")

    def test_window_peak_not_latest_pnl_controls_improvement(self):
        self.position[rule.HISTORY_KEY][40][2] = "6.7"
        self.assert_hold("PNL_IMPROVING")
        self.assertEqual(Decimal(self.shadow()["improvement_pp"]), 2)

    def test_bullish_4h_holds(self):
        self.snapshot["tokens"][TOKEN]["momentum"]["4h_pct"] = 2
        self.assert_hold("POSITIVE_MOMENTUM")

    def test_stale_trend_holds(self):
        self.snapshot["updated_at"] = (self.chain.clock - timedelta(seconds=301)).isoformat()
        self.assert_hold("STALE_TREND")

    def test_incomplete_flow_holds(self):
        del self.snapshot["tokens"][TOKEN]["flow"]["4h"]
        self.assert_hold("INSUFFICIENT_TREND")

    def test_stale_price_is_not_recorded(self):
        self.assert_hold("STALE_PRICE", (self.chain.clock - timedelta(seconds=301)).isoformat())
        self.assertEqual(len(self.chain.position()[rule.HISTORY_KEY]), 96)
        self.quote_call.assert_not_called()

    def test_partial_done_disables_rule(self):
        self.position["profit_partial_done"] = True
        self.assert_hold("PARTIAL_ALREADY_DONE")

    def test_trailing_armed_disables_rule(self):
        self.position["trailing_armed"] = True
        self.assert_hold("TRAILING_ARMED")

    def test_restart_recovers_real_history_from_disk(self):
        self.snapshot["updated_at"] = None
        self.assert_hold("STALE_TREND")
        SAVE_STATE(self.chain.state)
        self.chain.state = LOAD_STATE()
        self.snapshot.update(self.market_snapshot())
        self.assert_hold(None)
        self.assertEqual(self.shadow()["history_coverage"], 1)

    def test_persisted_time_exit_is_preserved_not_replayed(self):
        intent = {"sell_reason": rule.REASON, "stage": "READY_TO_SWAP", "sell_intent_id": "old"}
        self.chain.state["pending_sells"][TOKEN] = dict(intent)
        self.assertEqual(self.evaluate()["status"], "LEGACY_TIME_EXIT_REQUIRES_RECONCILIATION")
        self.assertEqual(self.chain.state["pending_sells"][TOKEN], intent)
        self.assert_no_execution()

    def test_sparse_history(self):
        self.position[rule.HISTORY_KEY] = [self.position[rule.HISTORY_KEY][0]]
        self.assert_hold("INSUFFICIENT_HISTORY")