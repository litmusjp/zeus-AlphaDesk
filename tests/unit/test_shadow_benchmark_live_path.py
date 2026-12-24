import asyncio
from datetime import UTC, datetime, timedelta
from time import perf_counter
from zoneinfo import ZoneInfo

import httpx
import pytest

from packages.connected.direct_evidence import DirectEvidenceProvider
from tests.unit.test_managed_review_gate_v2 import _gate_client

URL = "/api/v2/option-trade-assessments"


def _setup(role, *, delta=0.8, put=False, missing_vix=False, cboe="ok"):
    now = datetime.now(UTC)
    day = now.astimezone(ZoneInfo("America/New_York")).date()
    expiry = day + timedelta(days=150)
    symbol = f"SPY{expiry:%y%m%d}{'P' if put else 'C'}00500000"
    dates = []
    cursor = day - timedelta(days=1)
    while len(dates) < 55:
        if cursor.weekday() < 5:
            dates.append(cursor)
        cursor -= timedelta(days=1)
    dates.reverse()
    last = dates[-1]
    calls = []

    async def handler(request):
        path = request.url.path
        calls.append((request.url.host, path, request.url.params.get("limit")))
        if request.url.host == "cdn.cboe.com":
            assert "APCA-API-KEY-ID" not in request.headers
            if cboe == "slow":
                await asyncio.sleep(0.8)
            if cboe == "down":
                return httpx.Response(503)
            rows = dates[-12:-1] if missing_vix else dates[-11:]
            content = "DATE,OPEN,HIGH,LOW,CLOSE\n" + "".join(
                f"{d:%m/%d/%Y},19,20,18,19\n" for d in rows
            )
            return httpx.Response(200, text=content)
        if path.endswith("/calendar"):
            rows = [{"date": d.isoformat(), "open": "09:30", "close": "16:00"} for d in dates]
            if day.weekday() < 5:
                rows.append({"date": day.isoformat(), "open": "09:30", "close": "23:59"})
            return httpx.Response(200, json=rows)
        if path.endswith("/stocks/bars"):
            limit = int(request.url.params["limit"])
            rows = [
                {"t": f"{d}T05:00:00Z", "o": 100 + i, "c": 101 + i, "v": 1000}
                for i, d in enumerate(dates)
            ]
            return httpx.Response(200, json={"bars": {"SPY": list(reversed(rows[-limit:]))}})
        if path.endswith("/stocks/snapshots"):
            snap = {
                "latestTrade": {"p": 205, "t": now.isoformat()},
                "dailyBar": {"o": 200, "v": 3000, "t": now.isoformat()},
                "prevDailyBar": {"c": 200, "t": f"{last}T05:00:00Z"},
            }
            return httpx.Response(200, json={"SPY": snap, "QQQ": snap})
        if path.endswith("/news"):
            return httpx.Response(200, json={"news": []})
        if path.endswith("/options/snapshots"):
            return httpx.Response(
                200,
                json={
                    "snapshots": {
                        symbol: {
                            "latestQuote": {
                                "bp": 1.95,
                                "ap": 2.05,
                                "bs": 10,
                                "as": 10,
                                "t": now.isoformat(),
                            },
                            "greeks": {"delta": delta, "gamma": 0.01, "theta": -0.01, "vega": 0.1},
                        }
                    }
                },
            )
        if "/options/contracts/" in path:
            return httpx.Response(
                200,
                json={
                    "id": "fixture",
                    "symbol": symbol,
                    "underlying_symbol": "SPY",
                    "expiration_date": expiry.isoformat(),
                    "strike_price": "500",
                    "type": "put" if put else "call",
                    "size": "100",
                    "tradable": True,
                    "status": "active",
                    "open_interest": "1000",
                },
            )
        raise AssertionError(f"unexpected fixture request {request.url}")

    provider = DirectEvidenceProvider("fixture", "fixture", transport=httpx.MockTransport(handler))
    client, _, _, _ = _gate_client()
    client.app.state.trade_assessment_provider_factory = lambda _: provider
    client.app.state.settings.managed_quality_agent_ids_csv = "fixture-agent"
    setattr(client.app.state.settings, f"shadow_{role}_agent_id", "fixture-agent")
    proposal = {"legs": [{"symbol": symbol, "side": "buy"}], "quantity": 1, "limit_price": "2"}
    return client, proposal, calls


def _post(client, proposal, shadow=True):
    headers = {"X-AlphaDesk-Agent-ID": "fixture-agent"} if shadow else {}
    start = perf_counter()
    response = client.post(URL, json=proposal, headers=headers)
    elapsed = perf_counter() - start
    assert response.status_code == 200, response.text
    return response.json(), elapsed


@pytest.mark.parametrize(
    "role,delta,put,expected",
    [
        ("barometer", 0.8, False, "PASS"),
        ("barometer", 0.8, True, "FAIL"),
        ("yardstick", 0.8, False, "PASS"),
        ("yardstick", 0.5, False, "FAIL"),
    ],
)
def test_cold_live_wire_benchmark(role, delta, put, expected):
    client, proposal, calls = _setup(role, delta=delta, put=put)
    body, _ = _post(client, proposal)
    assert body["benchmark_check"]["status"] == expected, body
    assert any(host == "cdn.cboe.com" for host, _, _ in calls)
    assert any(path.endswith("/stocks/bars") and limit == "26" for _, path, limit in calls)


def test_cold_missing_latest_cboe_blocks():
    client, proposal, _ = _setup("barometer", missing_vix=True)
    body, _ = _post(client, proposal)
    assert body["benchmark_check"]["status"] == "DATA_BLOCK", body


@pytest.mark.parametrize("cboe", ["slow", "down"])
def test_shadow_degradation_preserves_assessment(cboe):
    baseline_client, proposal, _ = _setup("barometer", cboe=cboe)
    baseline, baseline_time = _post(baseline_client, proposal, shadow=False)
    client, proposal, _ = _setup("barometer", cboe=cboe)
    result, shadow_time = _post(client, proposal)
    assert baseline["decision"] != "UNAVAILABLE", baseline
    for field in ("decision", "signal_score", "blocking_reasons"):
        assert result[field] == baseline[field], (field, baseline, result)
    assert result["benchmark_check"]["status"] == "DATA_BLOCK"
    print(
        f"{cboe} baseline={baseline_time:.3f}s shadow={shadow_time:.3f}s "
        f"added={shadow_time - baseline_time:.3f}s"
    )
    assert shadow_time < 1.5
