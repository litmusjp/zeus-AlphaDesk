from datetime import UTC, datetime

import httpx
import pytest

from packages.connected.benchmark_inputs import BenchmarkInputCache, _completed_dates


def test_calendar_uses_actual_close_and_skips_holiday():
    calendar = [
        {"date": "2026-11-25", "close": "16:00"},
        {"date": "2026-11-27", "close": "13:00"},
    ]
    assert _completed_dates(calendar, datetime(2026, 11, 27, 17, 59, tzinfo=UTC)) == ["2026-11-25"]
    assert _completed_dates(calendar, datetime(2026, 11, 27, 18, 0, tzinfo=UTC)) == [
        "2026-11-25",
        "2026-11-27",
    ]


@pytest.mark.asyncio
async def test_cache_miss_is_immediate_and_vix_failure_does_not_block_spy():
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.host == "cdn.cboe.com":
            assert "APCA-API-KEY-ID" not in request.headers
            return httpx.Response(503)
        if request.url.path.endswith("calendar"):
            return httpx.Response(200, json=[{"date": "2026-11-25", "close": "16:00"}])
        return httpx.Response(
            200, json={"bars": {"SPY": [{"t": "2026-11-25T05:00:00Z", "o": 500, "c": 502}]}}
        )

    cache = BenchmarkInputCache(
        {"APCA-API-KEY-ID": "fixture"}, transport=httpx.MockTransport(handler)
    )
    assert cache.get() is None
    assert not calls
    await cache._task
    assert cache._value.spy_bars[0]["date"] == "2026-11-25"
    assert cache._value.vix_bars == []
    assert len(calls) == 3
