"""Compare immutable paired same-input observations; never authorizes cutover."""
import json
import sys
from decimal import Decimal
from pathlib import Path

from real_market_price import parse_timestamp


def compare(samples):
    """Samples must be collected independently from BOTH workers, not self-replays."""
    first = last = None
    count = 0
    for pair in samples:
        at = parse_timestamp(pair["observed_at"])
        if at is None or (last and not 0 < (at - last).total_seconds() <= 120):
            raise ValueError("invalid timestamps or missing coverage")
        first = first or at
        last = at
        old, shadow = pair["scanner"], pair["shadow"]
        if (not old["worker_id"] or not shadow["worker_id"] or old["worker_id"] == shadow["worker_id"]
                or not old["block_hash"] or old["block_hash"] != shadow["block_hash"]
                or old["pending"] != shadow["pending"]):
            raise ValueError("unmatched source, chain block or pending intents")
        if not old["positions"] or old["positions"].keys() != shadow["positions"].keys():
            raise ValueError("unmatched lot set")
        for key, a in old["positions"].items():
            b = shadow["positions"][key]
            mark_at = parse_timestamp(a["price_timestamp"])
            if mark_at is None or not 0 <= (at - mark_at).total_seconds() <= 300:
                raise ValueError("stale comparison mark")
            for field in ("price_timestamp", "price_source", "partial_done", "trailing_armed",
                          "action", "reason"):
                if a[field] != b[field]:
                    raise ValueError(f"{key}: {field} differs")
            for field in ("quantity_raw", "wallet_raw", "basis", "price"):
                x, y = Decimal(str(a[field])), Decimal(str(b[field]))
                if not x.is_finite() or x <= 0 or x != y:
                    raise ValueError(f"{key}: {field} differs")
            if Decimal(str(a["quantity_raw"])) != Decimal(str(a["wallet_raw"])):
                raise ValueError(f"{key}: chain balance differs")
        count += 1
    if not first or (last - first).total_seconds() < 48 * 3600:
        raise ValueError("less than 48 continuous hours of paired evidence")
    return count


if __name__ == "__main__":
    with Path(sys.argv[1]).open(encoding="utf-8") as source:
        print(f"Compared {compare(json.loads(line) for line in source)} paired observations; no authority granted")
