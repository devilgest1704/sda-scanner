import json
from datetime import datetime, timezone

import pytest

import real_accounting_health
from scripts import publish_real_accounting as publication


def _candidate():
    return {
        "schema_version": 1, "chain_id": 97453, "wallet": "0xwallet",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "pagination_exhausted": True, "bot_reconciliation_status": "COMPLETE",
        "bot_unresolved_transactions": [], "open_positions": [], "buy_transactions": [],
        "validation": {"all_pagination_exhausted": True, "router_evidence_verified": True,
                       "detail_fetch_errors": {}, "log_fetch_errors": {},
                       "cash_reconciliation_zero": True, "ledger_loaded": True,
                       "open_positions_valued": True},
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


@pytest.mark.parametrize("failure", ["start", "failure", "missing", "incomplete", "logs", "wallet"])
def test_incomplete_rebuild_never_replaces_snapshot(paths, failure):
    original = publication.SNAPSHOT.read_bytes()
    candidate = _candidate()
    report = {"reconciliation_status": "COMPLETE"}
    if failure == "incomplete":
        candidate["bot_reconciliation_status"] = "INCOMPLETE"
    elif failure == "logs":
        candidate["validation"]["router_evidence_verified"] = False
    elif failure == "wallet":
        report["reconciliation_status"] = "INCOMPLETE"
    if failure != "missing":
        (paths / "candidate_accounting_state.json").write_text(json.dumps(candidate), encoding="utf-8")
        (paths / "real_accounting_report.json").write_text(json.dumps(report), encoding="utf-8")
    outcome = failure if failure in {"start", "failure"} else "success"
    assert not publication.publish(outcome)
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


def test_rollout_waits_for_a_fresh_approved_fail_closed_worker():
    now = datetime.now(timezone.utc)
    worker = {"accounting_sync_health_version": 1, "enabled": True, "dry_run": False,
              "worker_code_approval": "APPROVED", "code_integrity": "OK",
              "worker_code_sha": "a" * 40, "lastWorkerHeartbeat": now.isoformat()}
    assert real_accounting_health.worker_ready(worker, now)
    for changed in ({"accounting_sync_health_version": None}, {"worker_code_approval": "PENDING"},
                    {"code_integrity": "CODE_SHA_DRIFT"}, {"lastWorkerHeartbeat": "2020-01-01T00:00:00Z"}):
        assert not real_accounting_health.worker_ready({**worker, **changed}, now)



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

    assert not publication.publish("success")
    health = json.loads(publication.HEALTH.read_text(encoding="utf-8"))
    diagnostic = json.loads((paths / "failed_rebuild_diagnostics.json").read_text(encoding="utf-8"))
    assert health["latest_rebuild_failure_reason"] == "FULL_WALLET_RECONCILIATION_INCOMPLETE"
    assert diagnostic["bot_reconciliation_status"] == "COMPLETE"
    assert diagnostic["full_wallet_reconciliation_status"] == "INCOMPLETE"
    assert diagnostic["cash_reconciliation_delta"] == "0E-18"
    assert tx_ledger in diagnostic["affected_transaction_hashes"]
    assert tx_unmatched in diagnostic["affected_transaction_hashes"]



def test_collector_retry_attempts_are_persisted_without_raw_request_details(paths):
    (paths / "collector.log").write_text(chr(10).join([
        "ACCOUNTING_RETRY explorer_http status=429 attempt=1",
        "ACCOUNTING_RETRY rpc_exception method=eth_getBlockByNumber type=Timeout attempt=1",
        "collector completed",
    ]), encoding="utf-8")
    assert publication._collector_retry_count() == 2
