"""Pure scale algorithm. Replay-safe — no I/O, no clocks of its own."""

from dataclasses import dataclass
from typing import NamedTuple


@dataclass(frozen=True)
class QueueMetrics:
    not_started: int
    accepted: int
    running: int


@dataclass(frozen=True)
class DecideConfig:
    cooldown_seconds: int
    warm_floor: int
    asg_min_size: int
    asg_max_size: int


@dataclass(frozen=True)
class DecideState:
    idle_since: float | None


class DecideResult(NamedTuple):
    next_desired: int
    state: DecideState


def decide(
    state: DecideState,
    metrics: QueueMetrics,
    current: int,
    cfg: DecideConfig,
    now: float,
) -> DecideResult:
    pending = metrics.not_started + metrics.accepted

    if pending > 0:
        next_desired = min(current + 1, cfg.asg_max_size)
        new_state = DecideState(idle_since=None)
    elif metrics.running > 0:
        next_desired = current
        new_state = DecideState(idle_since=None)
    else:
        if state.idle_since is None:
            next_desired = current
            new_state = DecideState(idle_since=now)
        elif now - state.idle_since >= cfg.cooldown_seconds:
            next_desired = cfg.warm_floor
            new_state = state
        else:
            next_desired = current
            new_state = state

    next_desired = max(cfg.asg_min_size, min(next_desired, cfg.asg_max_size))
    return DecideResult(next_desired=next_desired, state=new_state)
