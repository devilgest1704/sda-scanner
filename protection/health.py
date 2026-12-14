"""Exit 0/1/2 for OK/warning/critical. Run from an independent monitoring process."""
import json
import sys
from pathlib import Path

from real_market_price import parse_timestamp
from protection.worker import utcnow


def assess(health, now):
    def age(stamp):
        when = parse_timestamp(stamp)
        if when is None or when > now:
            return float("inf")
        return (now - when).total_seconds()

    heartbeat = age(health.get("last_heartbeat_at"))
    if heartbeat >= 180 or health.get("mode") != "READ_ONLY":
        return 2, "WORKER_DOWN_OR_INVALID"
    worst = max([heartbeat] + [
        age(health.get("last_evaluated_by_position", {}).get(r["position_id"] or r["token"],
                                                            health.get("worker_started_at")))
        for r in health.get("positions", [])])
    if worst >= 180:
        return 2, "SELL_PROTECTION_OVERDUE"
    if (worst >= 120 or not health.get("cycle_ok") or not health.get("wallet_consistent")
            or health.get("fresh_evaluated") != health.get("managed_positions")):
        return 1, "SELL_PROTECTION_DEGRADED"
    return 0, "SHADOW_HEALTHY_NOT_LIVE"


if __name__ == "__main__":
    try:
        code, message = assess(json.loads(Path(sys.argv[1]).read_text()), utcnow())
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        code, message = 2, "MISSING_OR_INVALID_HEALTH"
    print(message)
    sys.exit(code)
