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
