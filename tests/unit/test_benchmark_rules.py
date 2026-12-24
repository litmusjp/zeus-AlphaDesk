from datetime import date, timedelta

import pytest

from packages.connected.benchmark_rules import evaluate_benchmark

DATES = [(date(2026, 11, 1) + timedelta(days=i)).isoformat() for i in range(25)]
CALL = {"legs": [{"symbol": "SPY270430C00500000", "side": "buy"}]}
PUT = {"legs": [{"symbol": "SPY270430P00500000", "side": "buy"}]}
SPREAD = {"legs": [CALL["legs"][0], {"symbol": "SPY270430C00510000", "side": "sell"}]}


def run_rule(*, spy=None, vix=None, proposal=CALL, agent="barometer", **kwargs):
    spy = (
        spy
        if spy is not None
        else [{"date": d, "close": 100 + i, "open": 99 + i} for i, d in enumerate(DATES)]
    )
    vix = vix if vix is not None else [{"date": d, "close": 15} for d in DATES[-11:]]
    return evaluate_benchmark(
        agent_id=agent, session_dates=DATES, spy_bars=spy, vix_bars=vix, proposal=proposal, **kwargs
    )


def test_a_matches_only_single_long_call():
    result = run_rule()
    assert result["status"] == "PASS" and result["rule"] == "A"
    assert run_rule(proposal=SPREAD)["status"] == "FAIL"
    assert run_rule(proposal=PUT)["status"] == "FAIL"


def test_b_and_c_precedence():
    spy = [{"date": d, "close": 130 - i, "open": 129 - i} for i, d in enumerate(DATES)]
    vix = [{"date": d, "close": 18} for d in DATES[-11:]]
    vix[-2]["close"], vix[-1]["close"] = 19, 22
    assert (
        run_rule(spy=spy, vix=vix, proposal=PUT)["rule"],
        run_rule(spy=spy, vix=vix, proposal=PUT)["status"],
    ) == ("B", "PASS")
    vix[-2]["close"], vix[-1]["close"] = 24, 22
    result = run_rule(spy=spy, vix=vix, proposal=SPREAD)
    assert result["rule"] == "C" and result["status"] == "PASS"
    assert run_rule(spy=spy, vix=vix, proposal=CALL)["status"] == "FAIL"


def test_no_setup_and_no_trial_fallback():
    spy = [{"date": d, "close": 130 - i, "open": 131 - i} for i, d in enumerate(DATES)]
    vix = [{"date": d, "close": 20} for d in DATES[-11:]]
    vix[-1]["close"] = 21
    result = run_rule(spy=spy, vix=vix, proposal=PUT)
    assert result["rule"] == "NO_SETUP" and result["status"] == "FAIL"


@pytest.mark.parametrize("mutation", ["missing", "misaligned", "partial", "invalid", "open"])
def test_incomplete_data_blocks(mutation):
    spy = [{"date": d, "close": 100 + i, "open": 99 + i} for i, d in enumerate(DATES)]
    if mutation == "missing":
        spy.pop()
    if mutation == "misaligned":
        spy[-1]["date"] = DATES[-2]
    if mutation == "partial":
        spy[-1]["complete"] = False
    if mutation == "invalid":
        spy[-1]["close"] = float("nan")
    if mutation == "open":
        del spy[-1]["open"]
    assert run_rule(spy=spy)["status"] == "DATA_BLOCK"


def test_yardstick_inclusive_delta_and_dte_use_assessment_date():
    # Expiry 2027-04-30 is 180 days after 2026-11-01 and 120 after 2026-12-31.
    dates = [(date(2026, 10, 8) + timedelta(days=i)).isoformat() for i in range(25)]
    spy = [{"date": dates[-1], "close": 100}]
    base = dict(agent_id="yardstick", session_dates=dates, spy_bars=spy, proposal=CALL)
    for assessment, delta in [("2026-11-01", 0.75), ("2026-12-31", 0.85)]:
        assert evaluate_benchmark(**base, as_of=assessment, delta=delta)["status"] == "PASS"
    assert evaluate_benchmark(**base, as_of="2026-12-31", delta=0.851)["status"] == "FAIL"
    assert evaluate_benchmark(**base, as_of="2027-01-01", delta=0.8)["status"] == "FAIL"
    assert evaluate_benchmark(**base, delta=None)["status"] == "DATA_BLOCK"
    assert evaluate_benchmark(**{**base, "spy_bars": []}, delta=0.8)["status"] == "DATA_BLOCK"


def test_rejects_non_spy_and_non_atomic_spread():
    non_spy = {"legs": [{"symbol": "QQQ270430C00500000", "side": "buy"}]}
    assert run_rule(proposal=non_spy)["status"] == "FAIL"
    unequal = {
        "legs": [
            CALL["legs"][0],
            {"symbol": "SPY270430C00510000", "side": "sell", "ratio_quantity": 2},
        ]
    }
    assert run_rule(proposal=unequal)["status"] == "FAIL"


def test_decimal_provider_values_are_finite_wire_numbers():
    from decimal import Decimal

    from packages.connected.benchmark_rules import _bars, _number

    day = date(2026, 12, 22)
    assert _number(Decimal("0.85"))
    assert not _number(Decimal("NaN"))
    assert _bars([{"date": day.isoformat(), "close": Decimal("17.35")}], [day]) == [
        {"date": day.isoformat(), "close": 17.35}
    ]
