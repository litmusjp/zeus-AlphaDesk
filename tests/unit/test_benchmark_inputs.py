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


@pytest.mark.asyncio
async def test_complete_inputs_are_sorted_and_cached_for_session(monkeypatch):
    from datetime import timedelta

    from packages.connected import benchmark_inputs as module

    now = datetime(2026, 11, 27, 19, 0, tzinfo=UTC)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(module, "datetime", FixedDatetime)
    days = [(now.date() - timedelta(days=i)).isoformat() for i in range(25, 0, -1)]
    calendar = [{"date": day, "close": "16:00"} for day in days]
    spy = [{"t": day + "T05:00:00Z", "o": 500, "c": 502} for day in reversed(days)]
    csv = "DATE,CLOSE\n" + "".join(f"{datetime.fromisoformat(day):%m/%d/%Y},20\n" for day in days)
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.host == "cdn.cboe.com":
            return httpx.Response(200, text=csv)
        if request.url.path.endswith("calendar"):
            return httpx.Response(200, json=calendar)
        return httpx.Response(200, json={"bars": {"SPY": spy}})

    cache = BenchmarkInputCache({}, transport=httpx.MockTransport(handler))
    assert cache.get() is None
    value = await cache.wait()
    assert [bar["date"] for bar in value.spy_bars] == days
    assert [bar["date"] for bar in value.vix_bars] == days[-11:]
    cache._attempted_at -= 3600
    assert cache.get() is value
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_retry_fetches_only_missing_vix(monkeypatch):
    from datetime import timedelta

    from packages.connected import benchmark_inputs as module

    now = datetime(2026, 11, 27, 19, 0, tzinfo=UTC)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(module, "datetime", FixedDatetime)
    days = [(now.date() - timedelta(days=i)).isoformat() for i in range(25, 0, -1)]
    calls = []

    def handler(request):
        calls.append(request.url.host + request.url.path)
        if request.url.host == "cdn.cboe.com":
            return httpx.Response(503)
        if request.url.path.endswith("calendar"):
            return httpx.Response(200, json=[{"date": d, "close": "16:00"} for d in days])
        return httpx.Response(
            200, json={"bars": {"SPY": [{"t": d + "T05:00:00Z", "o": 1, "c": 1} for d in days]}}
        )

    cache = BenchmarkInputCache({}, transport=httpx.MockTransport(handler))
    await cache.wait()
    cache._attempted_at -= 61
    await cache.wait()
    assert len(calls) == 4
    assert calls[-1].startswith("cdn.cboe.com")
