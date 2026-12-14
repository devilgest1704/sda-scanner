"""Block-bound reads only. There is deliberately no generic RPC client in the worker API."""
import re
from datetime import datetime, timezone
from decimal import Decimal

import requests

import real_trading_config as cfg


def address(value):
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
        raise ValueError("invalid address")
    return value.lower()


class Reader:
    def __init__(self, url, wallet):
        self.url = url
        self.wallet = address(wallet)

    def _read(self, method, params):
        if method not in {"eth_chainId", "eth_getBlockByNumber", "eth_call", "eth_getLogs", "eth_getTransactionReceipt"}:
            raise ValueError("not a read method")
        res = requests.post(self.url, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                            "params": params}, timeout=(2, 4), allow_redirects=False)
        res.raise_for_status()
        data = res.json()
        if "error" in data or "result" not in data:
            raise ValueError("RPC read failed: " + method)
        return data["result"]

    def head(self):
        if int(self._read("eth_chainId", []), 16) != 97453:
            raise ValueError("unexpected chain")
        return self._read("eth_getBlockByNumber", ["latest", False])

    def canonical(self, block):
        return self._read("eth_getBlockByNumber", [block["number"], False])["hash"] == block["hash"]

    def wallet_transfers(self, start, end):
        """Bounded range, both directions, including tokens absent from the position book."""
        if not 0 <= start <= end or end - start >= 1000:
            raise ValueError("invalid log range")
        topic = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
        who = "0x" + self.wallet[2:].zfill(64)
        events = {}
        for topics in ([topic, who], [topic, None, who]):
            logs = self._read("eth_getLogs", [{"fromBlock": hex(start), "toBlock": hex(end), "topics": topics}])
            for item in logs:
                if item.get("removed") or not start <= int(item["blockNumber"], 16) <= end:
                    raise ValueError("inconsistent wallet logs")
                if len(item["topics"]) != 3:  # ERC721 has an indexed token ID.
                    continue
                tx = item["transactionHash"].lower()
                index = int(item["logIndex"], 16)
                events[(tx, index)] = {
                    "token": address(item["address"]), "tx": tx, "log_index": index,
                    "block_hash": item["blockHash"], "block": int(item["blockNumber"], 16),
                    "from": address("0x" + item["topics"][1][-40:]),
                    "to": address("0x" + item["topics"][2][-40:]), "quantity_raw": str(int(item["data"], 16)),
                }
        return list(events.values())

    def block_hash(self, number):
        return self._read("eth_getBlockByNumber", [hex(number), False])["hash"]

    def _uint(self, call, block):
        data = self._read("eth_call", [call, block["number"]])
        if not isinstance(data, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", data):
            raise ValueError("expected an ABI uint256")
        return int(data, 16)

    def balance(self, token, block):
        data = cfg.BALANCE_OF_SELECTOR + self.wallet[2:].zfill(64)
        return self._uint({"to": address(token), "data": data}, block)

    def decimals(self, token, block):
        n = self._uint({"to": address(token), "data": "0x313ce567"}, block)
        if n > 36:
            raise ValueError("unverified decimals")
        return n

    def reference(self, token, decimals, block):
        from real_trader import build_exact_input_single
        seen = datetime.fromtimestamp(int(block["timestamp"], 16), timezone.utc)
        best = 0
        tier = None
        for fee in (100, 500, 3000, 10000):
            data = build_exact_input_single(cfg.WSDA_ADDRESS, token, fee, self.wallet,
                                            int(seen.timestamp()) + 120, 10**18, 0)
            try:
                qty = self._uint({"from": self.wallet, "to": cfg.ROUTER_ADDRESS,
                                  "value": hex(10**18), "data": data}, block)
            except ValueError:
                continue
            if qty > best:
                best, tier = qty, fee
        if best:
            return {"price_sda": str(Decimal(10)**decimals / best), "timestamp": seen.isoformat(),
                    "fee_tier": tier, "source": "pinet_swap_buy_reference_1_sda"}
        return None

    def receipt_status(self, tx, block):
        if not re.fullmatch(r"0x[0-9a-fA-F]{64}", tx):
            raise ValueError("invalid transaction hash")
        r = self._read("eth_getTransactionReceipt", [tx])
        if not r:
            return "PENDING_OR_UNKNOWN"
        if (r["transactionHash"].lower() != tx.lower()
                or int(r["blockNumber"], 16) > int(block["number"], 16)
                or not self.canonical({"number": r["blockNumber"], "hash": r["blockHash"]})):
            return "UNVERIFIED"
        return {"0x1": "MINED_REQUIRES_ACCOUNTING", "0x0": "REVERTED"}[r["status"]]
