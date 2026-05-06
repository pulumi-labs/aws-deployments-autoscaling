"""Table tests for the pure scale algorithm."""

from autoscaler.decide import DecideConfig, DecideState, QueueMetrics, decide


CFG = DecideConfig(
    cooldown_seconds=600,
    warm_floor=0,
    asg_min_size=0,
    asg_max_size=5,
)


def metrics(not_started: int = 0, accepted: int = 0, running: int = 0) -> QueueMetrics:
    return QueueMetrics(not_started=not_started, accepted=accepted, running=running)


def test_scale_up_increments_by_one():
    state = DecideState(idle_since=None)
    next_desired, new_state = decide(state, metrics(not_started=3), current=2, cfg=CFG, now=1000.0)
    assert next_desired == 3
    assert new_state.idle_since is None


def test_scale_up_caps_at_max_size():
    state = DecideState(idle_since=None)
    next_desired, _ = decide(state, metrics(not_started=10), current=5, cfg=CFG, now=1000.0)
    assert next_desired == 5


def test_running_holds_capacity():
    state = DecideState(idle_since=999.0)
    next_desired, new_state = decide(state, metrics(running=2), current=3, cfg=CFG, now=1000.0)
    assert next_desired == 3
    assert new_state.idle_since is None


def test_idle_starts_timer():
    state = DecideState(idle_since=None)
    next_desired, new_state = decide(state, metrics(), current=2, cfg=CFG, now=1000.0)
    assert next_desired == 2
    assert new_state.idle_since == 1000.0


def test_idle_below_cooldown_holds():
    state = DecideState(idle_since=900.0)
    next_desired, new_state = decide(state, metrics(), current=2, cfg=CFG, now=1000.0)
    assert next_desired == 2
    assert new_state.idle_since == 900.0


def test_idle_at_cooldown_scales_to_warm_floor():
    state = DecideState(idle_since=400.0)
    next_desired, new_state = decide(state, metrics(), current=2, cfg=CFG, now=1000.0)
    assert next_desired == 0
    assert new_state.idle_since == 400.0


def test_warm_floor_nonzero_kept_after_cooldown():
    cfg = DecideConfig(cooldown_seconds=600, warm_floor=1, asg_min_size=0, asg_max_size=5)
    state = DecideState(idle_since=400.0)
    next_desired, _ = decide(state, metrics(), current=3, cfg=cfg, now=1000.0)
    assert next_desired == 1


def test_accepted_treated_as_pending():
    state = DecideState(idle_since=None)
    next_desired, new_state = decide(state, metrics(accepted=1), current=0, cfg=CFG, now=1000.0)
    assert next_desired == 1
    assert new_state.idle_since is None


def test_pending_resets_idle_timer():
    state = DecideState(idle_since=999.0)
    next_desired, new_state = decide(state, metrics(not_started=1), current=1, cfg=CFG, now=1000.0)
    assert next_desired == 2
    assert new_state.idle_since is None


def test_min_size_floor_respected():
    cfg = DecideConfig(cooldown_seconds=600, warm_floor=0, asg_min_size=1, asg_max_size=5)
    state = DecideState(idle_since=400.0)
    next_desired, _ = decide(state, metrics(), current=2, cfg=cfg, now=1000.0)
    assert next_desired == 1
