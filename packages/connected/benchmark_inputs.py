"""Nonblocking, bounded market inputs for shadow benchmark assessments."""

from __future__ import annotations

import asyncio
import csv
import io
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

import httpx

_MARKET_ZONE = ZoneInfo("America/New_York")
_CACHE_SECONDS = 60
_VIX_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"


@dataclass(frozen=True)
class BenchmarkInputs:
    session: str
    session_dates: list[str]
    spy_bars: list[dict[str, Any]]
    vix_bars: list[dict[str, Any]]
    checked_at: datetime
    provenance: dict[str, str]


def _completed_dates(calendar: list[dict], now: datetime) -> list[str]:
    """Calendar close is in New York local time, including special early closes."""
    result = []
    for row in calendar:
        day = date.fromisoformat(row["date"])
        close = time.fromisoformat(row["close"])
        if close.tzinfo is not None:
            raise ValueError("unexpected calendar close timezone")
        if datetime.combine(day, close, _MARKET_ZONE) <= now:
            result.append(day.isoformat())
    if len(result) != len(set(result)):
        raise ValueError("duplicate calendar session")
    return sorted(result)[-25:]


def _spy_bars(rows: list[dict]) -> list[dict[str, Any]]:
    result = []
    for row in rows:
        stamp = datetime.fromisoformat(row["t"].replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError("naive bar timestamp")
        opened, close = Decimal(str(row["o"])), Decimal(str(row["c"]))
        if not opened.is_finite() or not close.is_finite() or min(opened, close) <= 0:
            raise ValueError("invalid SPY price")
        result.append(
            {
                "date": stamp.astimezone(_MARKET_ZONE).date().isoformat(),
                "open": opened,
                "close": close,
            }
        )
    return result


def _vix_bars(content: str) -> list[dict[str, Any]]:
    result = []
    for row in csv.DictReader(io.StringIO(content)):
        day = datetime.strptime(row["DATE"], "%m/%d/%Y").date().isoformat()
        close = Decimal(row["CLOSE"])
        if not close.is_finite() or close <= 0:
            raise ValueError("invalid VIX price")
        result.append({"date": day, "close": close})
    return result[-60:]


class BenchmarkInputCache:
    def __init__(self, headers: dict[str, str], *, transport=None):
        self._headers = headers
        self._transport = transport
        self._value: BenchmarkInputs | None = None
        self._task: asyncio.Task[None] | None = None
        self._attempted_at = float("-inf")
        self._calendar: list[dict] = []

    def get(self) -> BenchmarkInputs | None:
        now = datetime.now(UTC)
        age = monotonic() - self._attempted_at
        value = self._value
        try:
            current = value is not None and (
                value.session == now.astimezone(_MARKET_ZONE).date().isoformat()
                and value.session_dates == _completed_dates(self._calendar, now)
            )
        except (KeyError, TypeError, ValueError):
            current = False
        if (age >= _CACHE_SECONDS or (value is not None and not current)) and (
            self._task is None or self._task.done()
        ):
            self._attempted_at = monotonic()
            self._task = asyncio.create_task(self._refresh(now))
        if value is None or age >= _CACHE_SECONDS or not current:
            return None
        return value

    async def _fetch_vix(self, client: httpx.AsyncClient) -> str:
        async with asyncio.timeout(3), client.stream("GET", _VIX_URL) as response:
            response.raise_for_status()
            if response.url.scheme != "https":
                raise ValueError("unexpected Cboe transport")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > 4 * 1024 * 1024:
                    raise ValueError("oversized Cboe response")
            return data.decode("utf-8-sig")

    async def _refresh(self, now: datetime) -> None:
        session = now.astimezone(_MARKET_ZONE).date()
        start = session - timedelta(days=75)
        try:
            async with (
                httpx.AsyncClient(
                    headers=self._headers,
                    timeout=2,
                    follow_redirects=False,
                    transport=self._transport,
                ) as alpaca,
                httpx.AsyncClient(
                    timeout=2, follow_redirects=True, max_redirects=2, transport=self._transport
                ) as cboe,
            ):

                async def fetch(client, url, params=None):
                    response = await client.get(url, params=params)
                    response.raise_for_status()
                    return response

                calendar_response, spy_response, vix_response = await asyncio.gather(
                    fetch(
                        alpaca,
                        "https://paper-api.alpaca.markets/v2/calendar",
                        {"start": start.isoformat(), "end": session.isoformat()},
                    ),
                    fetch(
                        alpaca,
                        "https://data.alpaca.markets/v2/stocks/bars",
                        {
                            "symbols": "SPY",
                            "timeframe": "1Day",
                            "start": start.isoformat(),
                            "end": now.isoformat(),
                            "limit": 26,
                            "sort": "desc",
                            "feed": "iex",
                        },
                    ),
                    self._fetch_vix(cboe),
                    return_exceptions=True,
                )
            if isinstance(calendar_response, BaseException):
                self._value = None
                return
            calendar = calendar_response.json()
            dates = _completed_dates(calendar, now)
            spy = []
            if not isinstance(spy_response, BaseException):
                try:
                    spy = [
                        bar
                        for bar in _spy_bars(spy_response.json()["bars"]["SPY"])
                        if bar["date"] in dates
                    ]
                except (KeyError, TypeError, ValueError, InvalidOperation):
                    pass
            vix = []
            if not isinstance(vix_response, BaseException):
                try:
                    vix = await asyncio.to_thread(_vix_bars, vix_response)
                    # Cboe spot dissemination can run past the underlying close.
                    # An unpublished same-session VIX close must block.
                    vix_cutoff = {
                        row["date"]: datetime.combine(
                            date.fromisoformat(row["date"]),
                            time.fromisoformat(row["close"]),
                            _MARKET_ZONE,
                        )
                        + timedelta(minutes=16)
                        for row in calendar
                    }
                    vix = [
                        bar
                        for bar in vix
                        if bar["date"] in vix_cutoff and vix_cutoff[bar["date"]] <= now
                    ]
                except (KeyError, TypeError, ValueError, InvalidOperation):
                    pass
            self._value = BenchmarkInputs(
                session.isoformat(),
                dates,
                spy,
                vix,
                now,
                {"spy": "alpaca_iex", "calendar": "alpaca", "vix": "cboe_csv"},
            )
            self._calendar = calendar
        except (httpx.HTTPError, KeyError, TypeError, ValueError, InvalidOperation):
            self._value = None
