"""STS -> Pulumi token mint with in-process cache.

Token mint is intentionally NOT a durable step: durable steps checkpoint
return values, and a token cached in a checkpoint would be replayed long
after expiry. The cache lives in process memory only.
"""

from __future__ import annotations

import time
from typing import Callable, Protocol


SAFETY_MARGIN_SECONDS = 60


class _Minter(Protocol):
    def __call__(self) -> tuple[str, float]: ...


class TokenCache:
    """Caches a (token, expires_at_epoch) pair until within 60s of expiry."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._token: str | None = None
        self._expires_at: float = 0.0

    def get(self, mint: _Minter) -> str:
        if self._token and self._clock() < self._expires_at - SAFETY_MARGIN_SECONDS:
            return self._token
        self._token, self._expires_at = mint()
        return self._token


_default_cache = TokenCache()


def get_pulumi_token(mint: _Minter) -> str:
    """Return a valid Pulumi access token, minting only when needed."""
    return _default_cache.get(mint)
