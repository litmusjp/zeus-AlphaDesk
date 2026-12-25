"""Pure, read-only comparison against the paper shadow benchmark rules.

The caller supplies authoritative expected completed session dates and bars already
checked for freshness. No provider, clock, or trading decision is accessed here.
"""

from __future__ import annotations

import itertools
import re
from datetime import date, datetime
from decimal import Decimal
from math import isfinite
from typing import Any
from zoneinfo import ZoneInfo

_BAROMETER = "barometer"
_YARDSTICK = "yardstick"
_OCC = re.compile(r"^([A-Z0-9]{1,6})(\d{6})([CP])(\d{8})$")
REPLACED_CHECKS = (
    "minimum_signal_score",
    "minimum_catalyst_confidence",
    "require_price_action_confirmation",
)
_QUALITY_CODES = {
    "minimum_signal_score",
    "score_below_threshold",
    "weak_catalyst_confidence",
    "price_action_not_confirming",
    "price_action_confirmation_policy",
}


def enforce_benchmark(result: dict[str, Any], benchmark: dict[str, Any]) -> None:
    """Apply a completed check to the existing assessment without recalculating its score."""
    if benchmark.get("status") == "PASS":
        today = datetime.now(ZoneInfo("America/New_York")).date()
        try:
            completed = date.fromisoformat(benchmark["session_date"])
            current = benchmark["as_of_session"] == today.isoformat() and completed <= today
        except (TypeError, KeyError, ValueError):
            current = False
        if not current:
            benchmark.update(status="DATA_BLOCK", reason="stale_or_missing_benchmark_session")
    if result["decision"] == "UNAVAILABLE":
        return
    status = benchmark.get("status")
    if status != "PASS":
        missing = status != "FAIL"
        result["decision"] = "UNAVAILABLE" if missing else "FAIL"
        result["retryable"] = missing
        result["blocking_reasons"].append(
            "benchmark_data_unavailable" if missing else "benchmark_failed"
        )
        result["remediation"].append(
            benchmark.get("reason") or "Benchmark evidence is unavailable."
        )
        return

    # The evaluator reports the minimum score twice, once as a strategy check and
    # again as a catalyst reason. Preserve every check outside this explicit set.
    checks = [c for c in result["checks"] if c["code"] not in _QUALITY_CODES]
    if not checks or not any(c["code"] == "minimum_signal_score" for c in result["checks"]):
        return
    # Standalone normally delegates its numeric cap to OP2. Keep that independent
    # broker limit and also apply the configured assessment spread ceiling here.
    limit = Decimal(str(result["policy_snapshot"]["execution_max_spread_ratio"]))
    for index, quote in enumerate(result["option_quotes"]):
        ratio = Decimal(quote["spread_ratio"])
        checks.append(
            {
                "code": f"leg_{index}_benchmark_spread",
                "passed": ratio <= limit,
                "actual": str(ratio),
                "threshold": str(limit),
                "message": "The quoted spread must meet the assessment policy.",
            }
        )
    checks.append(
        {
            "code": "benchmark_check",
            "passed": True,
            "actual": benchmark["rule"],
            "threshold": "PASS",
            "message": "The proposal passed the assigned benchmark.",
        }
    )
    failed = [c for c in checks if not c["passed"]]
    result["checks"] = checks
    result["blocking_reasons"] = [c["code"] for c in failed]
    result["remediation"] = [
        f"{c['code']}: actual={c['actual']}; required={c['threshold']}. {c['message']}"
        for c in failed
    ]
    result["decision"] = "FAIL" if failed else "PASS"
    result["replaced_checks"] = list(REPLACED_CHECKS)


def _get(value: Any, key: str, default: Any = None) -> Any:
    return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)


def _number(value: Any) -> bool:
    return (
        not isinstance(value, bool) and isinstance(value, (int, float, Decimal)) and isfinite(value)
    )


def _dates(values: Any) -> list[date]:
    if not isinstance(values, (list, tuple)) or len(values) != 25:
        raise ValueError("25 expected completed session dates are required")
    try:
        parsed = [date.fromisoformat(x) if isinstance(x, str) else x for x in values]
        if any(type(x) is not date for x in parsed) or any(
            a >= b for a, b in itertools.pairwise(parsed)
        ):
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError("expected session dates must be valid and strictly increasing") from None
    return parsed


def _bars(rows: Any, expected: list[date], *, latest_open: bool = False) -> list[dict]:
    if not isinstance(rows, (list, tuple)) or len(rows) != len(expected):
        raise ValueError("completed bar count does not match expected sessions")
    clean = []
    for row, day in zip(rows, expected, strict=False):
        close = _get(row, "close")
        if (
            _get(row, "date") not in (day, day.isoformat())
            or _get(row, "complete", True) is not True
            or not _number(close)
            or close <= 0
        ):
            raise ValueError("bars are missing, partial, invalid, or misaligned")
        clean.append({"date": day.isoformat(), "close": float(close)})
    if latest_open:
        opening = _get(rows[-1], "open")
        if not _number(opening) or opening <= 0:
            raise ValueError("latest SPY open is unavailable")
        clean[-1]["open"] = float(opening)
    return clean


def _shape(proposal: Any) -> tuple[str | None, date | None]:
    legs = _get(proposal, "legs")
    if (
        not isinstance(legs, (list, tuple))
        or not legs
        or _get(proposal, "stock_context") is not None
    ):
        return None, None
    parsed = []
    for leg in legs:
        symbol = _get(leg, "symbol")
        match = _OCC.fullmatch(symbol) if isinstance(symbol, str) else None
        if not match or match[1] != "SPY" or _get(leg, "ratio_quantity", 1) != 1:
            return None, None
        try:
            expiry = date.fromisoformat(
                "20" + match[2][:2] + "-" + match[2][2:4] + "-" + match[2][4:]
            )
        except ValueError:
            return None, None
        parsed.append((_get(leg, "side"), match[3], int(match[4]), expiry))
    if len(parsed) == 1 and parsed[0][0] == "buy":
        return ("long_call" if parsed[0][1] == "C" else "long_put"), parsed[0][3]
    if len(parsed) == 2:
        buys = [p for p in parsed if p[0] == "buy"]
        sells = [p for p in parsed if p[0] == "sell"]
        if (
            len(buys) == len(sells) == 1
            and buys[0][1] == sells[0][1] == "C"
            and buys[0][3] == sells[0][3]
            and buys[0][2] < sells[0][2]
        ):
            return "bull_call_debit_spread", buys[0][3]
    return None, None


def evaluate_benchmark(
    *,
    agent_id: str,
    session_dates: Any,
    spy_bars: Any = None,
    vix_bars: Any = None,
    proposal: Any,
    delta: Any = None,
    sources: Any = None,
    as_of: Any = None,
) -> dict:
    """Return a JSON-ready shadow result; DATA_BLOCK means unavailable evidence.

    session_dates must be 25 authoritative completed sessions, ordered oldest first.
    Each bar has date and close; complete=False is rejected. Barometer needs latest SPY open.
    Supply exactly those 25 SPY and final 11 VIX sessions for the barometer.
    """
    result = {
        "status": "DATA_BLOCK",
        "rule": None,
        "rule_version": "shadow-benchmark-v1",
        "session_date": None,
        "inputs": {},
        "sources": sources if sources is not None else {},
        "reason": None,
    }
    try:
        dates = _dates(session_dates)
        result["session_date"] = dates[-1].isoformat()
        if agent_id not in (_BAROMETER, _YARDSTICK):
            raise ValueError("unknown benchmark agent")
        shape, expiry = _shape(proposal)
        result["inputs"]["proposal_shape"] = shape
        if agent_id == _YARDSTICK:
            if not isinstance(spy_bars, (list, tuple)) or not spy_bars:
                raise ValueError("latest completed SPY bar is unavailable")
            _bars(spy_bars[-1:], dates[-1:])
            result["rule"] = "YARDSTICK"
            if shape != "long_call":
                result.update(status="FAIL", reason="yardstick requires a single long SPY call")
                return result
            if not _number(delta):
                raise ValueError("call delta is unavailable")
            try:
                assessment_date = (
                    date.fromisoformat(as_of) if isinstance(as_of, str) else (as_of or dates[-1])
                )
                if type(assessment_date) is not date or assessment_date < dates[-1]:
                    raise ValueError
            except ValueError:
                raise ValueError("invalid assessment date") from None
            dte = (expiry - assessment_date).days
            delta = float(delta)
            result["inputs"].update(dte=dte, delta=delta)
            passed = 120 <= dte <= 180 and 0.75 <= delta <= 0.85
            result.update(
                status="PASS" if passed else "FAIL",
                reason="yardstick criteria met"
                if passed
                else "yardstick DTE or delta outside range",
            )
            return result
        spy = _bars(spy_bars, dates, latest_open=True)
        vix = _bars(vix_bars, dates[-11:])
        closes = [r["close"] for r in spy]
        sma = sum(closes[-20:]) / 20
        prior_sma = sum(closes[-25:-5]) / 20
        slope = (sma / prior_sma - 1) * 100
        v0, v1 = vix[-1]["close"], vix[-2]["close"]
        base = sum(r["close"] for r in vix[:-1]) / 10
        above_open = closes[-1] > spy[-1]["open"]
        checks = {
            "C": v1 >= 22 and v1 / base >= 1.15 and v0 < v1 and v0 > base and above_open,
            "B": 16 <= v0 <= 24
            and v0 > v1
            and closes[-1] < sma
            and slope < 0
            and v0 / base >= 1.10,
            "A": v0 < 24 and closes[-1] > sma and slope >= -2,
        }
        regime = next((key for key, passed in checks.items() if passed), "NO_SETUP")
        result["rule"] = regime
        result["inputs"].update(
            spy_close=closes[-1],
            spy_open=spy[-1]["open"],
            sma20=sma,
            sma20_slope_5_sessions_pct=slope,
            vix0=v0,
            vix1=v1,
            vix_base=base,
            checks=checks,
        )
        required = {"A": "long_call", "B": "long_put", "C": "bull_call_debit_spread"}.get(regime)
        passed = required is not None and shape == required
        result.update(
            status="PASS" if passed else "FAIL",
            reason="benchmark criteria met"
            if passed
            else (
                "no completed-bar regime qualifies"
                if required is None
                else "proposal does not match regime"
            ),
        )
    except ValueError as exc:
        result["reason"] = str(exc)
    return result
