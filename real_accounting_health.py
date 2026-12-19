"""Shared validation for verified REAL accounting and its latest sync."""
import base64
import hashlib
import json
import os
import time
from datetime import UTC, datetime

import requests

HEALTH_URL = "https://api.github.com/repos/devilgest1704/sda-scanner/contents/real_accounting_sync_health.json"
WORKER_URL = "https://api.github.com/repos/devilgest1704/sda-scanner/contents/real_worker_status.json"


def snapshot_digest(snapshot):
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def timestamp(value):
    try:
        result = datetime.fromisoformat(str(value))
        return result.astimezone(UTC) if result.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _valid_hex(value, length):
    if not isinstance(value, str) or len(value) != length:
        return False
    try:
        int(value, 16)
    except ValueError:
        return False
    return True


def worker_ready(status, now, max_age=900):
    if not isinstance(status, dict):
        return False
    heartbeat = timestamp(status.get("lastWorkerHeartbeat"))
    approval = status.get("worker_code_approval")
    pinned_last_approved = (
        isinstance(approval, str)
        and approval.startswith("PINNED_TO_LAST_APPROVED")
        and _valid_hex(status.get("worker_code_sha"), 40)
        and _valid_hex(status.get("worker_head_sha"), 40)
        and _valid_hex(status.get("worker_pinned_fingerprint"), 64)
        and str(status.get("worker_run_id") or "").isdigit()
        and status.get("code_drift") == []
    )
    # A worker pinned to the last CI-approved code remains safe while wallet
    # sync is degraded: BUY stays fail-closed, and the read-only collector
    # must be allowed to rebuild the snapshot that restores wallet sync.
    return bool(
        status.get("accounting_sync_health_version") == 1
        and status.get("enabled") is True and status.get("dry_run") is False
        and (approval == "APPROVED" or pinned_last_approved)
        and status.get("code_integrity") == "OK"
        and status.get("worker_code_sha")
        and heartbeat is not None
        and 0 <= (now - heartbeat).total_seconds() <= max_age
    )


def sync_status(snapshot_sha256, generated_at, health, now, max_age, verified_block=None):
    if not isinstance(health, dict) or health.get("schema_version") != 1:
        return False, "blockchain sync health missing or invalid"
    # Wallet synchronization proves ownership, transaction history and balances.
    # Missing executable prices affect valuation, not those accounting facts.
    if health.get("bot_reconciliation_status") != "COMPLETE":
        return False, "BOT blockchain reconciliation incomplete"
    status = health.get("status")
    if status not in {"COMPLETE", "DEGRADED"}:
        return False, "blockchain sync health status invalid"
    if status == "DEGRADED" and not (
        health.get("bot_reconciliation_status") == "COMPLETE"
        and (
            (health.get("full_wallet_reconciliation_status") == "INCOMPLETE"
             and health.get("latest_rebuild_status") == "IN_PROGRESS")
            or (health.get("full_wallet_reconciliation_status") == "COMPLETE"
                and health.get("wallet_value_complete") is False)
        )
    ):
        return False, "BOT blockchain reconciliation degraded"
    if health.get("latest_rebuild_unresolved_transactions"):
        return False, "latest rebuild has unresolved transaction evidence"
    if not snapshot_sha256 or health.get("snapshot_sha256") != snapshot_sha256:
        return False, "blockchain sync health does not match accounting snapshot"
    if not generated_at or health.get("snapshot_generated_at") != generated_at:
        return False, "blockchain sync timestamp does not match accounting snapshot"
    last_verified = health.get("last_verified_generated_at")
    if last_verified != generated_at:
        return False, "last verified timestamp does not match accounting snapshot"
    if verified_block is None or health.get("last_verified_block") != verified_block:
        return False, "verified block does not match accounting snapshot"
    generated = timestamp(generated_at)
    if generated is None or not 0 <= (now - generated).total_seconds() <= max_age:
        return False, "stale blockchain snapshot"
    checked = timestamp(health.get("updated_at"))
    if checked is None:
        return False, "blockchain sync health timestamp missing or invalid"
    age = (now - checked).total_seconds()
    if checked < generated or age < 0 or age > max_age:
        return False, "stale blockchain sync health"
    return True, None


def sync_health(snapshot, health, now, max_age):
    if not isinstance(snapshot, dict):
        return False, "accounting snapshot missing"
    block = (snapshot.get("blockchain_range") or {}).get("latest_block")
    if isinstance(block, bool) or block is None:
        return False, "accounting snapshot verified block missing"
    try:
        block = int(block, 0) if isinstance(block, str) else int(block)
    except (TypeError, ValueError):
        return False, "accounting snapshot verified block invalid"
    return sync_status(
        snapshot_digest(snapshot), snapshot.get("generated_at"), health,
        now, max_age, verified_block=block,
    )


def remote_json(url):
    headers = {
        "Accept": "application/vnd.github.raw", "Cache-Control": "no-cache", "Pragma": "no-cache",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "sda-real-wallet-reconciliation/1.0",
    }
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    response = requests.get(url, params={"ref": "main", "_": str(int(time.time() * 1000))},
                            headers=headers, timeout=15)
    response.raise_for_status()
    value = response.json()
    if isinstance(value, dict) and value.get("encoding") == "base64":
        value = json.loads(base64.b64decode(value.get("content") or "").decode("utf-8"))
    return value
