import json
from datetime import datetime, timedelta, timezone

import pytest

import real_accounting_health
import real_wallet_reconciliation
from scripts import publish_real_accounting as publication


def _candidate():
    return {
        "schema_version": 1, "chain_id": 97453, "wallet": "0xwallet",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "blockchain_range": {"latest_block": 123456},
        "pagination_exhausted": True, "bot_reconciliation_status": "COMPLETE",
        "bot_unresolved_transactions": [], "open_positions": [], "buy_transactions": [],
        "validation": {"all_pagination_exhausted": True, "router_evidence_verified": True,
                       "detail_fetch_errors": {}, "log_fetch_errors": {},
                       "cash_reconciliation_zero": True, "ledger_loaded": True,
                       "open_positions_valued": True, "native_balance_verified": True},
        "bot_portfolio_value_sda": "120", "bot_portfolio_value_complete": True,
        "bot_portfolio_value_lower_bound": True,
    }


@pytest.fixture
def paths(monkeypatch, tmp_path):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    monkeypatch.setattr(publication, "EVIDENCE", evidence)
    monkeypatch.setattr(publication, "SNAPSHOT", tmp_path / "state.json")
    monkeypatch.setattr(publication, "HEALTH", tmp_path / "health.json")
    publication.SNAPSHOT.write_text('{"last":"verified"}\n', encoding="utf-8")
    return evidence


def test_bot_snapshot_health_accepts_index_lag_when_latest_rpc_cash_is_verified():
    candidate = _candidate()
    now = datetime.now(timezone.utc)
    candidate["wallet"] = "0xwallet"
    candidate["chain_id"] = 97453
    candidate["pagination_exhausted"] = True
    candidate["bot_unresolved_transactions"] = []
    candidate["validation"].update({
        "all_pagination_exhausted": True,
        "router_evidence_verified": True,
        "ledger_loaded": True,
        "native_balance_verified": True,
        "bot_wallet_balances_verified": True,
        "unmatched_sell_count": 0,
        "native_balance_index_verified": True,
        "native_balance_index_lag_zero": False,
    })
    health = {
        "schema_version": 1,
        "status": "COMPLETE",
        "bot_reconciliation_status": "COMPLETE",
        "full_wallet_reconciliation_status": "INCOMPLETE",
        "snapshot_sha256": real_accounting_health.snapshot_digest(candidate),
        "snapshot_generated_at": candidate["generated_at"],
        "last_verified_generated_at": candidate["generated_at"],
        "last_verified_block": 123456,
        "updated_at": now.isoformat(),
    }
    assert real_wallet_reconciliation.snapshot_health(candidate, now=now)[0] is True
    assert real_accounting_health.sync_health(
        candidate, health, now, max_age=20 * 60
    )[0] is True


def test_bot_snapshot_remains_fresh_when_full_wallet_rebuild_finishes_incomplete():
    snapshot = _candidate()
    now = datetime.now(timezone.utc)
    health = {
        "schema_version": 1,
        "status": "DEGRADED",
        "bot_reconciliation_status": "COMPLETE",
        "full_wallet_reconciliation_status": "INCOMPLETE",
        "wallet_value_complete": False,
        "latest_rebuild_status": "COMPLETE",
        "latest_rebuild_unresolved_transactions": [],
        "snapshot_sha256": real_accounting_health.snapshot_digest(snapshot),
        "snapshot_generated_at": snapshot["generated_at"],
        "last_verified_generated_at": snapshot["generated_at"],
        "last_verified_block": snapshot["blockchain_range"]["latest_block"],
        "updated_at": now.isoformat(),
    }
    assert real_accounting_health.sync_health(snapshot, health, now, 1200) == (True, None)


def test_verified_wallet_balances_remain_fresh_when_only_valuation_is_partial():
    snapshot = _candidate()
    now = datetime.now(timezone.utc)
    health = {
        "schema_version": 1,
        "status": "DEGRADED",
        "bot_reconciliation_status": "COMPLETE",
        "full_wallet_reconciliation_status": "COMPLETE",
        "wallet_value_complete": False,
        "latest_rebuild_status": "COMPLETE",
        "latest_rebuild_unresolved_transactions": [],
        "snapshot_sha256": real_accounting_health.snapshot_digest(snapshot),
        "snapshot_generated_at": snapshot["generated_at"],
        "last_verified_generated_at": snapshot["generated_at"],
        "last_verified_block": snapshot["blockchain_range"]["latest_block"],
        "updated_at": now.isoformat(),
    }
    assert real_accounting_health.sync_health(snapshot, health, now, 1200) == (True, None)


@pytest.mark.parametrize("failure", ["start", "failure", "missing", "incomplete", "logs"])
def test_incomplete_rebuild_never_replaces_snapshot(paths, failure):
    original = publication.SNAPSHOT.read_bytes()
    candidate = _candidate()
    report = {"reconciliation_status": "COMPLETE"}
    if failure == "incomplete":
        candidate["bot_reconciliation_status"] = "INCOMPLETE"
    elif failure == "logs":
        candidate["validation"]["router_evidence_verified"] = False
    if failure != "missing":
        (paths / "candidate_accounting_state.json").write_text(json.dumps(candidate), encoding="utf-8")
        (paths / "real_accounting_report.json").write_text(json.dumps(report), encoding="utf-8")
    outcome = failure if failure in {"start", "failure"} else "success"
    assert not publication.publish(outcome)
    assert publication.SNAPSHOT.read_bytes() == original
    assert json.loads(publication.HEALTH.read_text(encoding="utf-8"))["status"] == "DEGRADED"


def test_reconciled_bot_snapshot_publishes_verified_lower_bound_when_quotes_are_missing(paths):
    candidate = _candidate()
    candidate["validation"]["open_positions_valued"] = False
    candidate["bot_portfolio_value_complete"] = False
    candidate["bot_portfolio_value_lower_bound"] = True
    candidate["bot_portfolio_value_sda"] = "95.25"
    (paths / "candidate_accounting_state.json").write_text(json.dumps(candidate), encoding="utf-8")
    (paths / "real_accounting_report.json").write_text(
        json.dumps({"reconciliation_status": "INCOMPLETE"}), encoding="utf-8"
    )

    assert publication.publish("success")
    snapshot = json.loads(publication.SNAPSHOT.read_text(encoding="utf-8"))
    health = json.loads(publication.HEALTH.read_text(encoding="utf-8"))
    assert snapshot["bot_reconciliation_status"] == "COMPLETE"
    assert snapshot["bot_portfolio_value_sda"] == "95.25"
    assert snapshot["bot_portfolio_value_complete"] is False
    assert snapshot["bot_portfolio_value_lower_bound"] is True
    assert health["status"] == "COMPLETE"
    assert health["full_wallet_reconciliation_status"] == "INCOMPLETE"
    assert health["wallet_value_complete"] is None


def test_unverified_bot_portfolio_cannot_publish_partial_lower_bound(paths):
    candidate = _candidate()
    candidate["validation"]["open_positions_valued"] = False
    candidate["bot_portfolio_value_lower_bound"] = False
    (paths / "candidate_accounting_state.json").write_text(json.dumps(candidate), encoding="utf-8")
    (paths / "real_accounting_report.json").write_text(
        json.dumps({"reconciliation_status": "INCOMPLETE"}), encoding="utf-8"
    )
    original = publication.SNAPSHOT.read_bytes()
    assert not publication.publish("success")
    assert publication.SNAPSHOT.read_bytes() == original
    assert json.loads(publication.HEALTH.read_text(encoding="utf-8"))["status"] == "DEGRADED"


def test_complete_rebuild_publishes_matched_snapshot_and_health(paths):
    candidate = _candidate()
    (paths / "candidate_accounting_state.json").write_text(json.dumps(candidate), encoding="utf-8")
    (paths / "real_accounting_report.json").write_text('{"reconciliation_status":"COMPLETE"}', encoding="utf-8")
    assert publication.publish("success")
    snapshot = json.loads(publication.SNAPSHOT.read_text(encoding="utf-8"))
    health = json.loads(publication.HEALTH.read_text(encoding="utf-8"))
    assert snapshot == candidate
    assert real_accounting_health.sync_health(snapshot, health, datetime.now(timezone.utc), 1200) == (True, None)
    snapshot["open_positions"].append({"token": "changed"})
    assert not real_accounting_health.sync_health(snapshot, health, datetime.now(timezone.utc), 1200)[0]


def test_publication_rejects_candidate_with_older_timestamp_even_if_block_is_newer(paths):
    now = datetime.now(timezone.utc)
    previous = _candidate()
    previous["generated_at"] = (now - timedelta(minutes=1)).isoformat()
    previous["blockchain_range"] = {"latest_block": 100}
    publication.SNAPSHOT.write_text(json.dumps(previous), encoding="utf-8")
    digest = real_accounting_health.snapshot_digest(previous)
    publication.HEALTH.write_text(json.dumps({
        "schema_version": 1, "status": "COMPLETE",
        "snapshot_sha256": digest, "snapshot_generated_at": previous["generated_at"],
        "last_verified_generated_at": previous["generated_at"], "last_verified_block": 100,
    }), encoding="utf-8")

    candidate = _candidate()
    candidate["generated_at"] = (now - timedelta(minutes=2)).isoformat()
    candidate["blockchain_range"] = {"latest_block": 101}
    (paths / "candidate_accounting_state.json").write_text(json.dumps(candidate), encoding="utf-8")
    (paths / "real_accounting_report.json").write_text(
        json.dumps({"reconciliation_status": "COMPLETE"}), encoding="utf-8"
    )
    original = publication.SNAPSHOT.read_bytes()
    assert not publication.publish("success")
    assert publication.SNAPSHOT.read_bytes() == original
    health = json.loads(publication.HEALTH.read_text(encoding="utf-8"))
    assert health["latest_rebuild_failure_reason"] == "SNAPSHOT_NOT_NEWER"
    assert health["last_verified_generated_at"] == previous["generated_at"]


def test_publication_rejects_candidate_with_older_block_even_if_timestamp_is_newer(paths):
    now = datetime.now(timezone.utc)
    previous = _candidate()
    previous["generated_at"] = (now - timedelta(minutes=2)).isoformat()
    previous["blockchain_range"] = {"latest_block": 100}
    publication.SNAPSHOT.write_text(json.dumps(previous), encoding="utf-8")
    digest = real_accounting_health.snapshot_digest(previous)
    publication.HEALTH.write_text(json.dumps({
        "schema_version": 1, "status": "COMPLETE",
        "snapshot_sha256": digest, "snapshot_generated_at": previous["generated_at"],
        "last_verified_generated_at": previous["generated_at"], "last_verified_block": 100,
    }), encoding="utf-8")

    candidate = _candidate()
    candidate["generated_at"] = (now - timedelta(minutes=1)).isoformat()
    candidate["blockchain_range"] = {"latest_block": 99}
    (paths / "candidate_accounting_state.json").write_text(json.dumps(candidate), encoding="utf-8")
    (paths / "real_accounting_report.json").write_text(
        json.dumps({"reconciliation_status": "COMPLETE"}), encoding="utf-8"
    )
    original = publication.SNAPSHOT.read_bytes()
    assert not publication.publish("success")
    assert publication.SNAPSHOT.read_bytes() == original
    health = json.loads(publication.HEALTH.read_text(encoding="utf-8"))
    assert health["latest_rebuild_failure_reason"] == "SNAPSHOT_NOT_NEWER"
    assert health["last_verified_block"] == 100


def test_publication_accepts_newer_snapshot_at_same_chain_block(paths):
    now = datetime.now(timezone.utc)
    previous = _candidate()
    previous["generated_at"] = (now - timedelta(minutes=2)).isoformat()
    previous["blockchain_range"] = {"latest_block": 100}
    publication.SNAPSHOT.write_text(json.dumps(previous), encoding="utf-8")
    digest = real_accounting_health.snapshot_digest(previous)
    publication.HEALTH.write_text(json.dumps({
        "schema_version": 1, "status": "COMPLETE",
        "snapshot_sha256": digest, "snapshot_generated_at": previous["generated_at"],
        "last_verified_generated_at": previous["generated_at"], "last_verified_block": 100,
    }), encoding="utf-8")

    candidate = _candidate()
    candidate["generated_at"] = (now - timedelta(minutes=1)).isoformat()
    candidate["blockchain_range"] = {"latest_block": 100}
    (paths / "candidate_accounting_state.json").write_text(json.dumps(candidate), encoding="utf-8")
    (paths / "real_accounting_report.json").write_text(
        json.dumps({"reconciliation_status": "COMPLETE"}), encoding="utf-8"
    )
    assert publication.publish("success")
    snapshot = json.loads(publication.SNAPSHOT.read_text(encoding="utf-8"))
    assert snapshot["generated_at"] == candidate["generated_at"]
    assert snapshot["blockchain_range"]["latest_block"] == 100


def test_rollout_waits_for_a_fresh_approved_fail_closed_worker():
    now = datetime.now(timezone.utc)
    worker = {"accounting_sync_health_version": 1, "enabled": True, "dry_run": False,
              "worker_code_approval": "APPROVED", "code_integrity": "OK",
              "worker_code_sha": "a" * 40, "lastWorkerHeartbeat": now.isoformat()}
    assert real_accounting_health.worker_ready(worker, now)
    # The scanner watchdog considers a heartbeat fresh for 15 minutes. The
    # accounting collector must use the same boundary rather than blocking on
    # ordinary 3-5 minute scanner cycles.
    recent = {**worker, "lastWorkerHeartbeat": (now - timedelta(minutes=5)).isoformat()}
    assert real_accounting_health.worker_ready(recent, now)
    expired = {**worker, "lastWorkerHeartbeat": (now - timedelta(seconds=901)).isoformat()}
    assert not real_accounting_health.worker_ready(expired, now)
    for changed in ({"accounting_sync_health_version": None}, {"worker_code_approval": "PENDING"},
                    {"code_integrity": "CODE_SHA_DRIFT"}, {"lastWorkerHeartbeat": "2020-01-01T00:00:00Z"}):
        assert not real_accounting_health.worker_ready({**worker, **changed}, now)


def test_rollout_accepts_pinned_last_approved_worker_when_wallet_sync_is_failed():
    now=datetime.now(timezone.utc)
    worker={
        "accounting_sync_health_version":1,"enabled":True,"dry_run":False,
        "worker_code_approval":"PINNED_TO_LAST_APPROVED (main code PENDING)",
        "code_integrity":"OK","worker_code_sha":"a"*40,"worker_head_sha":"b"*40,
        "worker_pinned_fingerprint":"c"*64,"worker_run_id":"50011039387",
        "code_drift":[],"lastWorkerHeartbeat":now.isoformat(),
        "syncStatus":"FAILED","worker_health":"BUY_DATA_DEGRADED",
    }
    assert real_accounting_health.worker_ready(worker,now)
    for changed in (
        {"worker_pinned_fingerprint":None},
        {"worker_run_id":"not-a-run"},
        {"worker_head_sha":"invalid"},
        {"code_drift":["unexpected.py"]},
        {"code_integrity":"CODE_SHA_DRIFT"},
    ):
        assert not real_accounting_health.worker_ready({**worker,**changed},now)



def test_incomplete_rebuild_preserves_last_verified_metadata_and_writes_diagnostics(paths, monkeypatch):
    snapshot = _candidate()
    snapshot["blockchain_range"] = {"latest_block": 123456}
    publication.SNAPSHOT.write_text(json.dumps(snapshot), encoding="utf-8")
    digest = real_accounting_health.snapshot_digest(snapshot)
    publication.HEALTH.write_text(json.dumps({
        "schema_version": 1, "status": "COMPLETE",
        "snapshot_sha256": digest, "snapshot_generated_at": snapshot["generated_at"],
        "last_verified_generated_at": snapshot["generated_at"],
        "last_verified_block": 123456,
        "updated_at": snapshot["generated_at"],
    }), encoding="utf-8")
    (paths / "candidate_accounting_state.json").write_text(
        json.dumps({**snapshot, "bot_reconciliation_status": "INCOMPLETE"}),
        encoding="utf-8",
    )
    (paths / "real_accounting_report.json").write_text(
        json.dumps({"reconciliation_status": "INCOMPLETE", "cash_reconciliation_delta": "2.5"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("GITHUB_RUN_ID", "987654")
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)

    original = publication.SNAPSHOT.read_bytes()
    assert not publication.publish("success")
    assert publication.SNAPSHOT.read_bytes() == original
    health = json.loads(publication.HEALTH.read_text(encoding="utf-8"))
    assert health["last_verified_generated_at"] == snapshot["generated_at"]
    assert health["last_verified_block"] == 123456
    assert health["latest_rebuild_status"] == "INCOMPLETE"
    assert health["latest_rebuild_attempt_at"]
    diagnostic = json.loads((paths / "failed_rebuild_diagnostics.json").read_text(encoding="utf-8"))
    assert diagnostic["workflow_run_id"] == "987654"
    assert diagnostic["code_sha"] == "a" * 40
    assert diagnostic["cash_reconciliation_delta"] == "2.5"
    assert diagnostic["bot_reconciliation_status"] == "INCOMPLETE"


def test_start_preserves_verified_snapshot_identity_and_marks_attempt_in_progress(paths):
    snapshot = _candidate()
    publication.SNAPSHOT.write_text(json.dumps(snapshot), encoding="utf-8")
    digest = real_accounting_health.snapshot_digest(snapshot)
    publication.HEALTH.write_text(json.dumps({
        "schema_version": 1, "status": "COMPLETE",
        "snapshot_sha256": digest, "snapshot_generated_at": snapshot["generated_at"],
        "last_verified_generated_at": snapshot["generated_at"],
        "last_verified_block": 123,
    }), encoding="utf-8")
    assert not publication.publish("start")
    health = json.loads(publication.HEALTH.read_text(encoding="utf-8"))
    assert health["status"] == "DEGRADED"
    assert health["latest_rebuild_status"] == "IN_PROGRESS"
    assert health["last_verified_generated_at"] == snapshot["generated_at"]
    assert health["snapshot_sha256"] == digest



def test_collector_429_is_recorded_as_specific_failure_category(paths):
    (paths / "collector.log").write_text(
        "Traceback (most recent call last):\\nrequests.exceptions.HTTPError: 429 Client Error: Too Many Requests",
        encoding="utf-8",
    )
    category, reason = publication._collector_failure()
    assert category == "EXPLORER_HTTP_429"
    assert "HTTPError" in reason



def test_full_wallet_incomplete_diagnostics_preserve_bot_status_and_cash_delta(paths):
    candidate = _candidate()
    tx_ledger = "0x" + "11" * 32
    tx_unmatched = "0x" + "22" * 32
    (paths / "candidate_accounting_state.json").write_text(json.dumps(candidate), encoding="utf-8")
    report = {
        "bot_reconciliation_status": "COMPLETE",
        "reconciliation_status": "INCOMPLETE",
        "current_wallet_value_complete": False,
        "external_flows": {"cash_reconciliation_delta_sda": "0E-18"},
        "ledger_discrepancies": {"ledger_missing_sell_tx": [tx_ledger]},
        "unmatched_sells": [{"sell_tx": tx_unmatched, "proceeds_sda": "1"}],
    }
    (paths / "real_accounting_report.json").write_text(json.dumps(report), encoding="utf-8")

    assert publication.publish("success")
    snapshot = json.loads(publication.SNAPSHOT.read_text(encoding="utf-8"))
    health = json.loads(publication.HEALTH.read_text(encoding="utf-8"))
    assert snapshot == candidate
    assert health["status"] == "COMPLETE"
    assert health["bot_reconciliation_status"] == "COMPLETE"
    assert health["full_wallet_reconciliation_status"] == "INCOMPLETE"
    assert health["wallet_value_complete"] is False
    assert health["snapshot_sha256"] == real_accounting_health.snapshot_digest(candidate)
    assert health["latest_rebuild_status"] == "COMPLETE"



def test_collector_retry_attempts_are_persisted_without_raw_request_details(paths):
    (paths / "collector.log").write_text(chr(10).join([
        "ACCOUNTING_RETRY explorer_http status=429 attempt=1",
        "ACCOUNTING_RETRY rpc_exception method=eth_getBlockByNumber type=Timeout attempt=1",
        "collector completed",
    ]), encoding="utf-8")
    assert publication._collector_retry_count() == 2


def test_last_verified_snapshot_remains_valid_during_new_rebuild(paths):
    snapshot = _candidate()
    digest = real_accounting_health.snapshot_digest(snapshot)
    now = datetime.now(timezone.utc)
    health = {
        "schema_version": 1,
        "status": "DEGRADED",
        "latest_rebuild_status": "IN_PROGRESS",
        "bot_reconciliation_status": "COMPLETE",
        "full_wallet_reconciliation_status": "INCOMPLETE",
        "latest_rebuild_unresolved_transactions": [],
        "reason": "rebuild in progress",
        "snapshot_sha256": digest,
        "snapshot_generated_at": snapshot["generated_at"],
        "last_verified_generated_at": snapshot["generated_at"],
        "last_verified_block": snapshot["blockchain_range"]["latest_block"],
        "updated_at": now.isoformat(),
    }
    assert real_accounting_health.sync_health(snapshot, health, now, 1200) == (True, None)

    mismatched = {**health, "snapshot_sha256": "f" * 64}
    assert not real_accounting_health.sync_health(snapshot, mismatched, now, 1200)[0]

    wrong_verified_time = {**health, "last_verified_generated_at": "2020-01-01T00:00:00+00:00"}
    assert not real_accounting_health.sync_health(snapshot, wrong_verified_time, now, 1200)[0]

    failed_rebuild = {**health, "latest_rebuild_status": "FAILED"}
    # A failed new attempt does not invalidate the last verified snapshot while
    # its own digest, bot ledger and 20-minute freshness window remain valid.
    assert real_accounting_health.sync_health(snapshot, failed_rebuild, now, 1200) == (True, None)
