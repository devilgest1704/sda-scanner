import json
from unittest.mock import patch

from tools import real_sell_cycle_trace as trace


def test_trace_records_sell_before_discovery_and_worker_identity(tmp_path):
    (tmp_path / "real_paper_bridge_state.json").write_text(json.dumps({
        "real_positions_evaluated": 1,
        "sell_health": {"health": "SELL_UNVERIFIED", "protection_status": "UNVERIFIED"},
        "last_actions": [
            {"action": "SELL_DECISION", "token": "0x1", "status": "ERROR",
             "failure_category": "RPC_READ_TIMEOUT", "decision_action": None},
            {"action": "SELL_DECISION", "token": "0x2", "status": "NO_THRESHOLD",
             "decision_action": "HOLD"},
        ],
        "sell_position_evidence": {
            "0x1": {"failure_category": "RPC_READ_TIMEOUT"},
            "0x2": {"failure_category": None},
        },
    }), encoding="utf-8")
    (tmp_path / "real_trade_state.json").write_text(json.dumps({
        "positions": {"0x1": {}, "0x2": {}},
        "pending_sells": {"0x1": {"stage": "PENDING_CONFIRMATION"}},
    }), encoding="utf-8")

    with patch.dict("os.environ", {"WORKER_CODE_SHA": "worker-sha-test", "GITHUB_SHA": "workflow-head-test"}):
        trace.record("cycle_start", tmp_path, "2026-12-19T10:00:00+00:00")
        trace.record("sell_start", tmp_path, "2026-12-19T10:00:01+00:00")
        cycle = trace.record("sell_complete", tmp_path, "2026-12-19T10:00:04+00:00", exit_code=0)
        trace.record("whale_start", tmp_path, "2026-12-19T10:00:05+00:00")
        trace.record("market_start", tmp_path, "2026-12-19T10:00:08+00:00")
        cycle = trace.record("buy_start", tmp_path, "2026-12-19T10:00:12+00:00")

    assert cycle["worker_sha"] == "worker-sha-test"
    assert cycle["worker_head_sha"] == "workflow-head-test"
    assert cycle["cycle_start"] < cycle["sell_stage_start"] < cycle["sell_stage_completion"]
    assert cycle["sell_stage_completion"] < cycle["whale_discovery_start"]
    assert cycle["whale_discovery_start"] < cycle["market_discovery_start"]
    assert cycle["market_discovery_start"] < cycle["buy_discovery_start"]
    assert cycle["sell_stage_exit_code"] == 0
    assert cycle["positions_total"] == 2
    assert cycle["positions_evaluated"] == 1
    assert cycle["positions_skipped"] == 1
    assert cycle["rpc_failures"] == 1
    assert cycle["sell_decisions"] == 0
    assert cycle["sell_holds"] == 1
    assert cycle["pending_intents"] == 1
    assert cycle["sell_health"] == "UNVERIFIED"
    assert cycle["position_evidence"]["0x1"]["failure_category"] == "RPC_READ_TIMEOUT"

    saved = json.loads((tmp_path / trace.TRACE_FILE).read_text(encoding="utf-8"))
    assert saved["current"]["cycle_id"] == "2026-12-19T10:00:00+00:00"
    assert len(saved["cycles"]) == 1


def test_trace_keeps_history_across_worker_restart(tmp_path):
    trace.record("cycle_start", tmp_path, "2026-12-19T10:01:00+00:00")
    trace.record("sell_start", tmp_path, "2026-12-19T10:01:01+00:00")
    trace.record("sell_complete", tmp_path, "2026-12-19T10:01:02+00:00", exit_code=0)
    trace.record("cycle_start", tmp_path, "2026-12-19T10:02:00+00:00")
    saved = json.loads((tmp_path / trace.TRACE_FILE).read_text(encoding="utf-8"))
    assert len(saved["cycles"]) == 2
    assert saved["cycles"][0]["sell_stage_completion"] == "2026-12-19T10:01:02+00:00"
    assert saved["cycles"][1]["cycle_start"] == "2026-12-19T10:02:00+00:00"


def test_scanner_records_sell_before_whale_market_and_buy_discovery():
    from pathlib import Path

    source = Path("run_scanner_v18.sh").read_text(encoding="utf-8")
    cycle = source.index("trace_sell_cycle cycle_start")
    sell_start = source.index("trace_sell_cycle sell_start")
    sell_complete = source.index("trace_sell_cycle sell_complete")
    whale = source.index("trace_sell_cycle whale_start")
    market = source.index("trace_sell_cycle market_start")
    buy = source.index("trace_sell_cycle buy_start")
    assert cycle < sell_start < sell_complete < whale < market < buy
    assert "timeout --kill-after=15s 300s python -c 'from real_paper_bridge import reconcile" in source
    assert "timeout --kill-after=15s 300s python whale_scanner.py" in source
    assert 'timeout --kill-after=15s 300s "$@"' in source
    assert "real_sell_cycle_trace.json" in source


def test_scanner_shell_syntax_is_valid():
    import subprocess

    subprocess.run(["bash", "-n", "run_scanner_v18.sh"], check=True)


def test_trace_counts_retry_state_when_failed_intents_are_not_in_pending_sells(tmp_path):
    (tmp_path / "real_paper_bridge_state.json").write_text(json.dumps({
        "real_positions_evaluated": 1,
        "sell_health": {"protection_status": "ACTIVE"},
        "last_actions": [],
        "sell_position_evidence": {},
    }), encoding="utf-8")
    (tmp_path / "real_trade_state.json").write_text(json.dumps({
        "positions": {"0xbe7360fe473e65a4afee06c776440ec2e807182f": {"position_id": "position-1"}},
        "pending_sells": {},
        "sell_intents": {
            "failed-attempt-1": {
                "token": "0xbe7360fe473e65a4afee06c776440ec2e807182f",
                "status": "FAILED",
            },
            "failed-attempt-2": {
                "token": "0xbe7360fe473e65a4afee06c776440ec2e807182f",
                "status": "FAILED",
            },
        },
        "sell_retry": {
            "0xbe7360fe473e65a4afee06c776440ec2e807182f": {
                "token": "0xbe7360fe473e65a4afee06c776440ec2e807182f",
                "consecutive_failures": 2,
                "next_retry_at": "2026-12-19T10:20:06+00:00",
                "quarantined": False,
            },
        },
    }), encoding="utf-8")

    metrics = trace._sell_metrics(tmp_path)
    assert metrics["pending_intents"] == 0
    assert metrics["sell_retry_entries"] == 1
    assert metrics["failed_sell_intents"] == 2
