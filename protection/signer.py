"""Typed, keyless staging boundary. Mock identifiers cannot be broadcast."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from .journal import Journal, Lease


class Step(str, Enum):
    BUY = "buy_swap"
    APPROVAL = "approval"
    SWAP = "swap"
    UNWRAP = "unwrap"


class Role(str, Enum):
    BUY = "scanner_buy"
    SELL = "protection_sell"


def _address(value):
    if not isinstance(value, str) or not re.fullmatch("0x[0-9a-fA-F]{40}", value) or int(value, 16) == 0:
        raise ValueError("invalid address")
    return value.lower()


@dataclass(frozen=True, slots=True)
class SignerPolicy:
    chain_id: int
    wallet: str
    router: str
    wrapped: str
    tokens: frozenset[str]
    max_buy_raw: int
    max_sell_raw: int

    def __post_init__(self):
        if type(self.chain_id) is not int or not 0 < self.chain_id < 2**63:
            raise ValueError("invalid chain id")
        for field in ("wallet", "router", "wrapped"):
            object.__setattr__(self, field, _address(getattr(self, field)))
        object.__setattr__(self, "tokens", frozenset(_address(x) for x in self.tokens))
        reserved = {self.wallet, self.router, self.wrapped}
        if len(reserved) != 3 or not self.tokens or self.tokens & reserved:
            raise ValueError("invalid token allowlist or overlapping addresses")
        for limit in (self.max_buy_raw, self.max_sell_raw):
            if type(limit) is not int or not 0 < limit < 2**256:
                raise ValueError("invalid amount limit")


@dataclass(frozen=True, slots=True)
class SignRequest:
    intent_id: str
    step: Step
    idempotency_key: str
    amount_raw: int
    recipient: str

    def __post_init__(self):
        if type(self.step) is not Step or type(self.amount_raw) is not int or not 0 < self.amount_raw < 2**256:
            raise ValueError("expected approved operation and positive uint256 amount")
        object.__setattr__(self, "recipient", _address(self.recipient))


@dataclass(frozen=True)
class Prepared:
    tx_id: str
    request: SignRequest
    amount_raw: int
    generation: int
    nonce: int


class Signer(Protocol):
    def prepare(self, lease: Lease, request: SignRequest) -> Prepared: ...

    def broadcast(self, lease: Lease, tx_id: str) -> bool: ...


class MockSigner:
    """Only simulates an acknowledgement, in a *separate* fenced transaction."""

    def __init__(self, journal: Journal, policy: SignerPolicy, role: Role):
        if type(policy) is not SignerPolicy or type(role) is not Role:
            raise ValueError("explicit signer configuration and trusted role required")
        self._journal = journal
        self._policy = policy
        self._role = role

    def prepare(self, lease: Lease, request: SignRequest) -> Prepared:
        if type(request) is not SignRequest:
            raise ValueError("only typed operations accepted; no raw transaction or calldata")
        return self._journal._prepare_mock(lease, request, self._policy, self._role)

    def broadcast(self, lease: Lease, tx_id: str) -> bool:
        return self._journal._acknowledge_mock(lease, tx_id, self._policy, self._role)
