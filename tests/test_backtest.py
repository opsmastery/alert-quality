from datetime import timedelta

from conftest import T0, ListSource, at, make_config, series

from aqa.backtest import (
    Backtester,
    _eval,
    _intersect,
    _runs,
    _subtract,
    _to_grid,
    _union,
    simulate_alerts,
)
from aqa.models import Incident
from aqa.promql import leaves, parse
from aqa.rules import AlertRule


def rule(expr, for_s=0.0, kff=0.0, labels=None, name="R"):
    return AlertRule(name, expr, for_s, kff, labels or {}, {}, None, "g", None, 0)


def test_run_algebra():
    assert _runs([False, True, True, False, True]) == [(1, 3), (4, 5)]
    assert _union([[(0, 2), (5, 6)], [(1, 4)]]) == [(0, 4), (5, 6)]
    assert _intersect([(0, 5), (8, 10)], [(3, 9)]) == [(3, 5), (8, 9)]
    assert _subtract([(0, 10)], [(2, 3), (5, 7)]) == [(0, 2), (3, 5), (7, 10)]


def test_simulate_for_and_keep_firing_for():
    runs = [(0, 3), (5, 6), (10, 20)]
    # for 2 steps: the 1-step blip never fires; the others fire after 2 steps.
    assert simulate_alerts(runs, 2, 0) == [(2, 3), (12, 20)]
    # keep_firing_for 3 steps bridges the gap at 3..5 and continues without a new wait.
    assert simulate_alerts(runs, 0, 3) == [(0, 9), (10, 23)]


def test_and_unless_or_match_labels():
    n = 6
    t = T0
    a = _to_grid(
        [series({"svc": "x"}, [1, 1, 1, 1, 0, 0]), series({"svc": "y"}, [1] * 6)], t, 60, n
    )
    b = _to_grid([series({"svc": "x"}, [0, 0, 1, 1, 1, 1])], t, 60, n)
    tree = parse("a > 0.5 and b > 0.5")
    la, lb = leaves(tree)
    data = {id(la): a, id(lb): b}
    thr = {id(la): 0.5, id(lb): 0.5}
    got = {dict(k)["svc"]: v[1] for k, v in _eval(tree, data, thr).items()}
    assert got == {"x": [(2, 4)]}
    tree = parse("a > 0.5 unless b > 0.5")
    la, lb = leaves(tree)
    data = {id(la): a, id(lb): b}
    got = {dict(k)["svc"]: v[1] for k, v in _eval(tree, data, {id(la): 0.5, id(lb): 0.5}).items()}
    assert got == {"x": [(0, 2)], "y": [(0, 6)]}
    tree = parse("b > 0.5 or a > 0.5")
    lb2, la2 = leaves(tree)
    data = {id(la2): a, id(lb2): b}
    got = {dict(k)["svc"]: v[1] for k, v in _eval(tree, data, {id(la2): 0.5, id(lb2): 0.5}).items()}
    assert got == {"x": [(0, 6)], "y": [(0, 6)]}


def _spiky(n=24 * 60 * 7, incident_at=3000):
    vals = [10.0] * n
    for start in range(100, n - 10, 400):  # short spikes every ~6.7h, 3 minutes long
        for i in range(start, start + 3):
            vals[i] = 100.0
    for i in range(incident_at, incident_at + 40):
        vals[i] = 500.0
    return vals


def test_backtest_raises_for_and_keeps_the_incident():
    n = 24 * 60 * 7
    expr = 'sum(lag{service="orders"}) > 50'
    src = ListSource({'sum(lag{service="orders"})': [series({"service": "orders"}, _spiky(n))]})
    inc = Incident("I1", "backlog", at(3005), at(3040), service="orders")
    cfg = make_config()
    end = T0 + timedelta(minutes=n - 1)
    bt = Backtester(src, cfg, T0, end, [inc]).run(rule(expr, for_s=60), observed_firings=0)
    assert src.calls == ['sum(lag{service="orders"})']  # fetched once for the whole sweep
    assert bt.mode == "incidents"
    assert bt.current.caught == ["I1"] and bt.current.unrelated > 10
    rec = bt.recommended
    assert rec.caught == ["I1"] and rec.unrelated == 0
    assert bt.changed
    # The lead-time credit: an alert 15 minutes before the incident counts as catching it.
    assert rec.median_delay_min is not None and rec.median_delay_min >= -15


def test_backtest_never_drops_a_caught_incident():
    n = 600
    vals = [0.0] * n
    for i in range(100, 104):  # the incident's only signal is a short burst
        vals[i] = 10.0
    src = ListSource({"x": [series({}, vals)]})
    inc = Incident("I1", "short", at(100), at(110))
    end = T0 + timedelta(minutes=n - 1)
    bt = Backtester(src, make_config(), T0, end, [inc]).run(rule("x > 5"), 0)
    for r in bt.grid:
        if r.recommended:
            assert "I1" in r.caught


def test_noise_budget_mode_without_incidents():
    n = 60 * 24 * 14
    vals = [0.0] * n
    for start in range(0, n - 30, 300):
        length = 2 if (start // 300) % 5 else 20
        for i in range(start, start + length):
            vals[i] = 1.0
    src = ListSource({"q": [series({}, vals)]})
    end = T0 + timedelta(minutes=n - 1)
    bt = Backtester(src, make_config(), T0, end, []).run(rule("q > 0.5"), 0)
    assert bt.mode == "noise_budget"
    assert bt.recommended.alerts_per_week <= 2 * 1.01 or "no setting" in bt.reason
    assert bt.recommended.alerts >= 1  # never "tunes" a rule into silence


def test_threshold_in_normal_range_flag():
    import random

    rng = random.Random(1)
    vals = [0.6 + rng.gauss(0, 0.05) for _ in range(5000)]
    src = ListSource({"cpu": [series({"instance": "a"}, vals)]})
    end = T0 + timedelta(minutes=4999)
    bt = Backtester(src, make_config(), T0, end, []).run(rule("cpu > 0.65"), 0)
    assert bt.threshold_in_normal_range
    assert bt.baseline["k3"] > 0.65


def test_an_alert_already_firing_does_not_catch_an_incident():
    n = 400
    vals = [10.0] * n  # condition true the whole time: one long alert from t=0
    src = ListSource({"x": [series({}, vals)]})
    inc = Incident("I1", "later", at(200), at(220))
    end = T0 + timedelta(minutes=n - 1)
    bt = Backtester(src, make_config(), T0, end, [inc]).run(rule("x > 5"), 0)
    assert bt.current.caught == []


def test_noise_budget_never_makes_a_rule_more_sensitive():
    # Values hover around the threshold (the lab's ShopCheckoutErrorsFromLogs case): a lower
    # threshold plus keep_firing_for would "win" on alerts/week by firing all the time.
    import random

    rng = random.Random(3)
    n = 60 * 24 * 7
    vals = [8 + rng.gauss(0, 3) for _ in range(n)]
    src = ListSource({"q": [series({}, vals)]})
    end = T0 + timedelta(minutes=n - 1)
    bt = Backtester(src, make_config(), T0, end, []).run(
        rule("q > 5", for_s=300), 0, sweep_kff=True
    )
    rec = bt.recommended.setting
    assert rec.threshold >= 5 and rec.for_s >= 300


def test_incidents_mode_never_buys_catches_with_noise():
    # A rule far above its noise never fires. Incidents without a service are relevant to every
    # rule, so a threshold inside the noise would "catch" them by chance with hundreds of
    # alerts a week. That must not be recommended.
    import random

    rng = random.Random(1)
    n = 60 * 24 * 14
    vals = [10 + rng.gauss(0, 1) for _ in range(n)]
    src = ListSource({"cpu_usage": [series({"job": "api"}, vals)]})
    end = T0 + timedelta(minutes=n - 1)
    incs = [Incident(f"I{d}", "x", at(d * 1440 + 180), None) for d in range(1, 14, 2)]
    bt = Backtester(src, make_config(), T0, end, incs).run(rule("cpu_usage > 20", for_s=300), 0)
    rec = bt.recommended
    assert rec.unrelated <= bt.current.unrelated or rec.alerts_per_week <= 2
    assert rec.alerts_per_week <= 2
