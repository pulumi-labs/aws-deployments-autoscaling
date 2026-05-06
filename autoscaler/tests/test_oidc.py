"""Test the in-process OIDC -> Pulumi token cache."""

from autoscaler import oidc


class FakeClock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeMinter:
    def __init__(self) -> None:
        self.calls = 0
        self.next_token = "tok-1"
        self.next_expiry = 1000.0

    def __call__(self) -> tuple[str, float]:
        self.calls += 1
        return self.next_token, self.next_expiry


def test_first_call_mints_token():
    cache = oidc.TokenCache(clock=FakeClock(0.0))
    minter = FakeMinter()
    minter.next_expiry = 3600.0

    token = cache.get(minter)

    assert token == "tok-1"
    assert minter.calls == 1


def test_second_call_within_validity_returns_cached():
    clock = FakeClock(0.0)
    cache = oidc.TokenCache(clock=clock)
    minter = FakeMinter()
    minter.next_expiry = 3600.0

    cache.get(minter)
    clock.now = 100.0
    token = cache.get(minter)

    assert token == "tok-1"
    assert minter.calls == 1


def test_call_within_60s_of_expiry_remints():
    clock = FakeClock(0.0)
    cache = oidc.TokenCache(clock=clock)
    minter = FakeMinter()
    minter.next_expiry = 1000.0

    cache.get(minter)
    minter.next_token = "tok-2"
    minter.next_expiry = 4600.0
    clock.now = 941.0  # 59s before expiry

    token = cache.get(minter)

    assert token == "tok-2"
    assert minter.calls == 2


def test_call_just_outside_window_returns_cached():
    clock = FakeClock(0.0)
    cache = oidc.TokenCache(clock=clock)
    minter = FakeMinter()
    minter.next_expiry = 1000.0

    cache.get(minter)
    clock.now = 939.0  # 61s before expiry

    token = cache.get(minter)

    assert token == "tok-1"
    assert minter.calls == 1
