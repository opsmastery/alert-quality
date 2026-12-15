from datetime import datetime

import pytest

from aqa.promql import Leaf, PromQLSplitError, SetOp, leaves, parse, replace_threshold
from aqa.timeutil import UTC, format_duration, iso, parse_duration, parse_time


@pytest.mark.parametrize(
    "text,seconds",
    [
        ("0s", 0),
        ("90s", 90),
        ("5m", 300),
        ("1h30m", 5400),
        ("2d", 172800),
        (None, 0),
        ("", 0),
        (15, 15),
    ],
)
def test_parse_duration(text, seconds):
    assert parse_duration(text) == seconds


@pytest.mark.parametrize("bad", ["5", "5 m", "m5", "5x", "1h 5m"])
def test_parse_duration_rejects(bad):
    with pytest.raises(ValueError):
        parse_duration(bad)


def test_format_duration_round_trip():
    for s in (0, 60, 300, 5400, 90061):
        assert parse_duration(format_duration(s)) == s


def test_parse_time_handles_alertmanager_zero_and_nanos():
    assert parse_time("0001-01-01T00:00:00Z") is None
    t = parse_time("2026-11-01T10:00:00.123456789Z")
    assert t == datetime(2026, 11, 1, 10, 0, 0, 123456, tzinfo=UTC)
    assert iso(parse_time(t.replace(microsecond=0).timestamp())) == "2026-11-01T10:00:00Z"


def test_simple_threshold():
    tree = parse('rate(errors_total{job="api"}[5m]) > 0.05')
    assert isinstance(tree, Leaf)
    assert tree.lhs == 'rate(errors_total{job="api"}[5m])'
    assert tree.op == ">" and tree.threshold == 0.05


def test_literal_on_the_left_is_flipped():
    expr = "10 < sum(up)"
    tree = parse(expr)
    assert tree.lhs == "sum(up)" and tree.op == ">" and tree.threshold == 10
    assert replace_threshold(expr, tree, 20) == "20 < sum(up)"


def test_compound_rule_with_modifiers_and_precedence():
    expr = (
        "histogram_quantile(0.99, sum by (le) (rate(x_bucket[5m]))) > 0.5\n"
        "and on (service)\nsum by (service) (rate(req_total[5m])) > 10\n"
        'or absent(up{job="a"})'
    )
    tree = parse(expr)
    assert isinstance(tree, SetOp) and tree.op == "or"
    assert isinstance(tree.left, SetOp) and tree.left.op == "and"
    assert tree.left.on == ("service",)
    parts = leaves(tree)
    assert [p.threshold for p in parts] == [0.5, 10, None]
    assert parts[2].query() == 'absent(up{job="a"})'
    assert replace_threshold(expr, parts[1], 25).count("> 25") == 1


def test_comparisons_inside_functions_and_labels_are_not_split():
    tree = parse('count(up{job=~"a|b"} == 0) > 3')
    assert tree.lhs == 'count(up{job=~"a|b"} == 0)' and tree.threshold == 3


def test_bool_and_vector_comparisons_stay_opaque():
    assert not parse("a > bool 3").thresholded
    assert not parse("a > on(x) b").thresholded
    assert not parse("a > b").thresholded


def test_outer_parentheses_and_words_in_names():
    tree = parse("(sum(band_total) > 1) unless (sum(order_total) > 2)")
    assert isinstance(tree, SetOp) and tree.op == "unless"
    assert leaves(tree)[0].lhs == "sum(band_total)"


def test_unbalanced_brackets_raise():
    with pytest.raises(PromQLSplitError):
        parse("sum(rate(x[5m]) > 1")


def test_parse_time_accepts_any_fraction_length():
    # Go drops trailing zeros; Python 3.10 only parses 3 or 6 fraction digits on its own.
    for frac, micro in (
        ("1", 100000),
        ("98", 980000),
        ("988", 988000),
        ("9881", 988100),
        ("98812", 988120),
        ("988123", 988123),
        ("988123456", 988123),
    ):
        t = parse_time(f"2026-12-13T02:50:12.{frac}Z")
        assert t.microsecond == micro, frac
        assert t.tzinfo is UTC or t.utcoffset().total_seconds() == 0
    assert parse_time("2026-12-13T02:50:12.98+02:00").hour == 0
