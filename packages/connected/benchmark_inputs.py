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
_RETRY_SECONDS = 60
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
        self._changed = asyncio.Event()

    @staticmethod
    def _complete(value: BenchmarkInputs) -> bool:
        return (
            len(value.session_dates) == 25
            and [bar["date"] for bar in value.spy_bars] == value.session_dates
            and [bar["date"] for bar in value.vix_bars] == value.session_dates[-11:]
        )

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
        needs_refresh = not current or (value is not None and not self._complete(value))
        if (
            needs_refresh
            and (age >= _RETRY_SECONDS or (value is not None and not current))
            and (self._task is None or self._task.done())
        ):
            self._attempted_at = monotonic()
            self._task = asyncio.create_task(self._refresh(now))
            self._task.add_done_callback(lambda _: self._changed.set())
        return value if current else None

    async def wait(self, *, require_vix: bool = True) -> BenchmarkInputs | None:
        """Wait briefly for the required inputs without cancelling shared work."""

        async def ready():
            while True:
                self._changed.clear()
                value = self.get()
                if value is not None and (
                    self._complete(value)
                    if require_vix
                    else (
                        len(value.session_dates) == 25
                        and [bar["date"] for bar in value.spy_bars] == value.session_dates
                    )
                ):
                    return value
                if self._task is None or self._task.done():
                    return value
                await self._changed.wait()

        try:
            return await asyncio.wait_for(ready(), timeout=3.0)
        except TimeoutError:
            return self.get()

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

                previous = self._value
                same_session = previous is not None and previous.session == session.isoformat()
                dates_now = _completed_dates(self._calendar, now) if same_session else []
                same_dates = same_session and previous.session_dates == dates_now
                spy_ok = (
                    same_dates
                    and len(dates_now) == 25
                    and [bar["date"] for bar in previous.spy_bars] == dates_now
                )
                vix_ok = (
                    same_dates
                    and len(dates_now) == 25
                    and [bar["date"] for bar in previous.vix_bars] == dates_now[-11:]
                )

                async def cached(value):
                    return value

                vix_task = asyncio.create_task(
                    cached(previous.vix_bars) if vix_ok else self._fetch_vix(cboe)
                )
                calendar_response, spy_response = await asyncio.gather(
                    cached(self._calendar)
                    if same_session
                    else fetch(
                        alpaca,
                        "https://paper-api.alpaca.markets/v2/calendar",
                        {"start": start.isoformat(), "end": session.isoformat()},
                    ),
                    cached(previous.spy_bars)
                    if spy_ok
                    else fetch(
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
                    return_exceptions=True,
                )
                # Publish SPY as soon as its calendar is available.
                if not isinstance(calendar_response, BaseException):
                    try:
                        partial_calendar = (
                            calendar_response if same_session else calendar_response.json()
                        )
                        partial_dates = _completed_dates(partial_calendar, now)
                        rows = (
                            spy_response
                            if spy_ok
                            else _spy_bars(spy_response.json()["bars"]["SPY"])
                        )
                        partial_spy = sorted(
                            (bar for bar in rows if bar["date"] in partial_dates),
                            key=lambda b: b["date"],
                        )
                        self._calendar = partial_calendar
                        self._value = BenchmarkInputs(
                            session.isoformat(),
                            partial_dates,
                            partial_spy,
                            previous.vix_bars if vix_ok else [],
                            now,
                            {"spy": "alpaca_iex", "calendar": "alpaca", "vix": "cboe_csv"},
                        )
                        self._changed.set()
                    except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation):
                        pass
                try:
                    vix_response = await vix_task
                except Exception as exc:
                    vix_response = exc
            if isinstance(calendar_response, BaseException):
                self._value = None
                return
            calendar = calendar_response if same_session else calendar_response.json()
            dates = _completed_dates(calendar, now)
            spy = []
            if not isinstance(spy_response, BaseException):
                try:
                    rows = spy_response if spy_ok else _spy_bars(spy_response.json()["bars"]["SPY"])
                    spy = sorted(
                        (bar for bar in rows if bar["date"] in dates), key=lambda b: b["date"]
                    )
                except (KeyError, TypeError, ValueError, InvalidOperation):
                    pass
            vix = []
            if not isinstance(vix_response, BaseException):
                try:
                    rows = (
                        vix_response if vix_ok else await asyncio.to_thread(_vix_bars, vix_response)
                    )
                    # Cboe spot dissemination can run past the underlying close.
                    vix_cutoff = {
                        row["date"]: datetime.combine(
                            date.fromisoformat(row["date"]),
                            time.fromisoformat(row["close"]),
                            _MARKET_ZONE,
                        )
                        + timedelta(minutes=16)
                        for row in calendar
                    }
                    vix = sorted(
                        (
                            bar
                            for bar in rows
                            if bar["date"] in dates[-11:]
                            and bar["date"] in vix_cutoff
                            and vix_cutoff[bar["date"]] <= now
                        ),
                        key=lambda b: b["date"],
                    )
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
            self._changed.set()
        except (httpx.HTTPError, KeyError, TypeError, ValueError, InvalidOperation):
            self._value = None
        finally:
            self._changed.set()
