"""Read-only on-demand evidence. No scans, opportunities, LLMs or account equity."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from packages.connected.benchmark_inputs import BenchmarkInputCache, BenchmarkInputs
from packages.domain.options import Greeks, OptionContract, OptionQuote
from packages.domain.workflow import CatalystFeatures

_HISTORICAL_SESSION_COUNT = 24
_HISTORICAL_LOOKBACK_DAYS = 60
_RANGE_SESSION_COUNT = 20
STOCK_FEED = "iex"
NEWS_WINDOW_HOURS = 36
NEWS_LIMIT = 20


class EvidenceUnavailable(Exception):
    def __init__(self, code: str = "market_data_unavailable"):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class TradeEvidence:
    contracts: tuple[OptionContract, ...]
    features: CatalystFeatures
    features_at: datetime
    spot: Decimal
    greeks_at: datetime | None = None
    greeks_source: str | None = None
    market_data_feed: str = "indicative"
    market_data_quality: str = "testing_only"
    # Information only: the 20-session average high-low range (percent of the close) and where
    # the stock and news evidence came from. Never an input to the score or to a decision.
    average_range_pct: Decimal | None = None
    provenance: dict[str, Any] | None = None


def timestamp(value: Any) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError) as exc:
        raise EvidenceUnavailable("invalid_source_timestamp") from exc
    if parsed.tzinfo is None:
        raise EvidenceUnavailable("invalid_source_timestamp")
    return parsed


def number(value: Any) -> Decimal:
    parsed = Decimal(str(value))
    if not parsed.is_finite():
        raise EvidenceUnavailable("invalid_market_evidence")
    return parsed


def _features_and_news_count(
    stocks: dict,
    bars: list[dict],
    news: list[dict],
    underlying: str,
    liquidity: Decimal,
    *,
    calendar: list[dict] | None = None,
    now: datetime | None = None,
) -> tuple[CatalystFeatures, Decimal, datetime, int]:
    """Existing catalyst feature transformations, but with real source timestamps and liquidity."""
    now = now or datetime.now(UTC)
    market_zone = ZoneInfo("America/New_York")
    session = now.astimezone(market_zone).date()
    try:
        sessions = sorted(datetime.fromisoformat(row["date"]).date() for row in (calendar or []))
    except (KeyError, TypeError, ValueError) as exc:
        raise EvidenceUnavailable("invalid_market_calendar_evidence") from exc
    prior_sessions = [day for day in sessions if day < session]
    if session not in sessions or not prior_sessions:
        raise EvidenceUnavailable("market_calendar_evidence_missing")
    previous_session = max(prior_sessions)

    def session_date(value):
        return timestamp(value).astimezone(market_zone).date()

    for symbol in {underlying, "SPY", "QQQ"}:
        snap = stocks[symbol]
        trade_time = timestamp(snap["latestTrade"]["t"])
        daily_time = timestamp(snap["dailyBar"]["t"])
        previous_time = timestamp(snap["prevDailyBar"]["t"])
        if (
            trade_time > now
            or daily_time > now
            or previous_time > now
            or session_date(trade_time) != session
            or session_date(daily_time) != session
            or session_date(previous_time) != previous_session
        ):
            raise EvidenceUnavailable("stale_constituent_evidence")
    bar_dates = [session_date(bar["t"]) for bar in bars]
    expected_dates = prior_sessions[-_HISTORICAL_SESSION_COUNT:]
    if len(expected_dates) != _HISTORICAL_SESSION_COUNT:
        raise EvidenceUnavailable("historical_market_calendar_incomplete")
    historical_dates = sorted(day for day in bar_dates if day < session)
    if (
        len(bar_dates) != len(bars)
        or len(set(bar_dates)) != len(bar_dates)
        or historical_dates != expected_dates
        or any(day >= session for day in bar_dates)
    ):
        raise EvidenceUnavailable("stale_historical_evidence")
    eligible_news = []
    for article in news:
        if not isinstance(article, dict):
            continue
        try:
            published = timestamp(article.get("created_at"))
        except EvidenceUnavailable:
            continue
        symbols = article.get("symbols")
        headline = article.get("headline")
        if (
            now - timedelta(hours=36) <= published <= now
            and isinstance(symbols, list)
            and underlying in symbols
            and isinstance(headline, str)
            and headline.strip()
        ):
            eligible_news.append(article)
    stock = stocks[underlying]
    price = number(stock["latestTrade"]["p"])
    previous = number(stock["prevDailyBar"]["c"])
    opened = number(stock["dailyBar"]["o"])
    volume = number(stock["dailyBar"]["v"])
    # Current intraday volume must be compared with prior completed daily bars only.
    volumes = [number(b["v"]) for b in bars]
    if not volumes or min(price, previous, opened, volume, *volumes) <= 0:
        raise EvidenceUnavailable("historical_market_evidence_missing")
    average = sum(volumes) / len(volumes)
    if average <= 0:
        raise EvidenceUnavailable("historical_market_evidence_missing")
    positive = {
        "beats",
        "beat",
        "raises",
        "raised",
        "approval",
        "approved",
        "record",
        "growth",
        "wins",
    }
    negative = {
        "misses",
        "miss",
        "cuts",
        "cut",
        "lawsuit",
        "probe",
        "downgrade",
        "recall",
        "warning",
    }
    catalyst = (
        positive | negative | {"earnings", "guidance", "merger", "acquisition", "contract", "fda"}
    )
    words = " ".join(str(n["headline"]).lower() for n in eligible_news).split()
    positives = sum(word.strip(".,:;!?()") in positive for word in words)
    negatives = sum(word.strip(".,:;!?()") in negative for word in words)
    total = positives + negatives
    sentiment = Decimal(0) if total == 0 else Decimal(positives - negatives) / total
    catalyst_hits = sum(word.strip(".,:;!?()") in catalyst for word in words)
    confidence = min(
        Decimal(".15")
        + Decimal(len(eligible_news)) * Decimal(".06")
        + Decimal(catalyst_hits) * Decimal(".08"),
        Decimal(1),
    )

    def clamp(value):
        return min(max(value, Decimal(-1)), Decimal(1))

    def confirmation(symbol):
        snapshot = stocks[symbol]
        prior = number(snapshot["dailyBar"]["o"])
        latest = number(snapshot["latestTrade"]["p"])
        if min(prior, latest) <= 0:
            raise EvidenceUnavailable("benchmark_evidence_missing")
        return clamp((latest / prior - 1) * 20)

    observed = min(timestamp(stocks[s]["latestTrade"]["t"]) for s in {underlying, "SPY", "QQQ"})
    return (
        CatalystFeatures(
            catalyst_confidence=confidence,
            sentiment=sentiment,
            relative_volume=volume / average,
            price_momentum=clamp((price / opened - 1) * 20),
            gap_percent=(opened / previous - 1) * 100,
            market_confirmation=confirmation("SPY"),
            sector_confirmation=confirmation("QQQ"),
            liquidity_score=liquidity,
        ),
        price,
        observed,
        len(eligible_news),
    )


def features_from_observations(
    stocks: dict[str, Any],
    bars: list[dict[str, Any]],
    news: list[dict[str, Any]],
    underlying: str,
    liquidity: Decimal,
    *,
    calendar: list[dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> tuple[CatalystFeatures, Decimal, datetime]:
    """Existing catalyst feature transformations, but with real source timestamps and liquidity."""
    features, price, observed, _eligible = _features_and_news_count(
        stocks, bars, news, underlying, liquidity, calendar=calendar, now=now
    )
    return features, price, observed


def average_range_percent(bars: list[dict[str, Any]]) -> Decimal | None:
    """Mean of (high - low) / close in percent over the most recent completed sessions, or None."""
    try:
        recent = sorted(bars, key=lambda bar: str(bar["t"]), reverse=True)[:_RANGE_SESSION_COUNT]
        ranges = [(number(b["h"]) - number(b["l"])) / number(b["c"]) * 100 for b in recent]
        return sum(ranges, Decimal(0)) / Decimal(len(ranges)) if ranges else None
    except (KeyError, TypeError, ValueError, ArithmeticError, EvidenceUnavailable):
        return None


class DirectEvidenceProvider:
    def __init__(self, key: str, secret: str, *, transport=None):
        self._headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
        self._transport = transport
        self._benchmark_inputs = BenchmarkInputCache(self._headers, transport=transport)
        self._inflight: dict[tuple[str, ...], asyncio.Task[TradeEvidence]] = {}
        self._cache: OrderedDict[tuple[str, ...], tuple[float, TradeEvidence]] = OrderedDict()

    def get_benchmark_inputs(self) -> BenchmarkInputs | None:
        """Return cached shadow inputs immediately, starting a bounded refresh on a miss."""
        return self._benchmark_inputs.get()

    async def wait_benchmark_inputs(self, *, require_vix: bool = True) -> BenchmarkInputs | None:
        return await self._benchmark_inputs.wait(require_vix=require_vix)

    async def get_evidence(self, trade) -> TradeEvidence:
        symbols = tuple(sorted(leg.symbol for leg in trade.legs))
        cached = self._cache.get(symbols)
        if cached and monotonic() - cached[0] <= 1:
            return cached[1]
        try:
            task = self._inflight.get(symbols)
            if task is None:
                task = asyncio.create_task(self._fetch(symbols))
                self._inflight[symbols] = task

                def completed(done):
                    if self._inflight.get(symbols) is done:
                        self._inflight.pop(symbols, None)
                    if not done.cancelled():
                        done.exception()  # Consume failures when every caller timed out.

                task.add_done_callback(completed)
            evidence = await asyncio.shield(task)
        except EvidenceUnavailable:
            raise
        except (KeyError, TypeError, ValueError, ArithmeticError, httpx.HTTPError) as exc:
            raise EvidenceUnavailable() from exc
        self._cache[symbols] = (monotonic(), evidence)
        self._cache.move_to_end(symbols)
        if len(self._cache) > 128:
            self._cache.popitem(last=False)
        return evidence

    async def _fetch(self, symbols: tuple[str, ...]) -> TradeEvidence:
        underlying = symbols[0][:-15]
        now = datetime.now(UTC)
        market_zone = ZoneInfo("America/New_York")
        session = now.astimezone(market_zone).date()
        session_start = datetime.combine(session, datetime.min.time(), market_zone)
        start = datetime.combine(
            session - timedelta(days=_HISTORICAL_LOOKBACK_DAYS), datetime.min.time(), market_zone
        ).isoformat()
        # Alpaca treats the end as inclusive, so midnight itself can include today's bar.
        historical_end = (session_start - timedelta(microseconds=1)).isoformat()
        async with httpx.AsyncClient(
            headers=self._headers, timeout=2, follow_redirects=False, transport=self._transport
        ) as client:

            async def get(url, params=None):
                response = await client.get(url, params=params)
                if response.status_code in {401, 403}:
                    raise EvidenceUnavailable("market_data_permission_denied")
                response.raise_for_status()
                return response.json()

            stocks, history, headlines, snapshots, calendar, *references = await asyncio.gather(
                get(
                    "https://data.alpaca.markets/v2/stocks/snapshots",
                    {"symbols": ",".join(sorted({underlying, "SPY", "QQQ"})), "feed": STOCK_FEED},
                ),
                get(
                    "https://data.alpaca.markets/v2/stocks/bars",
                    {
                        "symbols": underlying,
                        "timeframe": "1Day",
                        "start": start,
                        "end": historical_end,
                        "limit": _HISTORICAL_SESSION_COUNT,
                        "sort": "desc",
                        "feed": STOCK_FEED,
                    },
                ),
                get(
                    "https://data.alpaca.markets/v1beta1/news",
                    {
                        "symbols": underlying,
                        "start": (now - timedelta(hours=NEWS_WINDOW_HOURS)).isoformat(),
                        "end": now.isoformat(),
                        "limit": NEWS_LIMIT,
                        "include_content": "false",
                    },
                ),
                get(
                    "https://data.alpaca.markets/v1beta1/options/snapshots",
                    {"symbols": ",".join(symbols), "feed": "indicative"},
                ),
                get(
                    "https://paper-api.alpaca.markets/v2/calendar",
                    {
                        "start": (session - timedelta(days=_HISTORICAL_LOOKBACK_DAYS)).isoformat(),
                        "end": session.isoformat(),
                    },
                ),
                *(
                    get(f"https://paper-api.alpaca.markets/v2/options/contracts/{symbol}")
                    for symbol in symbols
                ),
            )
        contracts = []
        for symbol, ref in zip(symbols, references, strict=True):
            if ref.get("symbol") != symbol:
                raise EvidenceUnavailable("contract_reference_identity_mismatch")
            snapshot = snapshots["snapshots"][symbol]
            q = snapshot["latestQuote"]
            g = snapshot.get("greeks")
            oi = ref.get("open_interest")
            contracts.append(
                OptionContract(
                    contract_id=ref["id"],
                    symbol=ref["symbol"],
                    underlying_symbol=ref["underlying_symbol"],
                    expiration=ref["expiration_date"],
                    strike=number(ref["strike_price"]),
                    option_type=ref["type"],
                    multiplier=int(ref["size"]),
                    tradable=ref["tradable"] and ref["status"] == "active",
                    quote=OptionQuote(
                        bid=number(q["bp"]),
                        ask=number(q["ap"]),
                        bid_size=q["bs"],
                        ask_size=q["as"],
                        quoted_at=timestamp(q["t"]),
                        open_interest=int(oi) if oi is not None else None,
                        greeks=Greeks(
                            **{n: number(g[n]) for n in ("delta", "gamma", "theta", "vega")}
                        )
                        if g
                        and all(g.get(n) is not None for n in ("delta", "gamma", "theta", "vega"))
                        else None,
                    ),
                )
            )
        # Contract liquidity comes from the proposed contracts, never a placeholder score.
        spreads = [
            max(
                Decimal(0),
                min(
                    Decimal(1),
                    c.quote.spread_ratio if c.quote.spread_ratio is not None else Decimal(1),
                ),
            )
            for c in contracts
        ]
        features, spot, observed, eligible = _features_and_news_count(
            stocks,
            history["bars"][underlying],
            headlines["news"],
            underlying,
            Decimal(1) - max(spreads),
            calendar=calendar,
        )
        returned = len(headlines["news"])
        provenance = {
            "stock_feed": STOCK_FEED,
            "benchmark_feed": STOCK_FEED,
            "benchmark_symbols": ["SPY", "QQQ"],
            "news": {
                "provider": "alpaca",
                "window_hours": NEWS_WINDOW_HOURS,
                "limit": NEWS_LIMIT,
                "articles_returned": returned,
                "articles_eligible": eligible,
                "cap_reached": returned >= NEWS_LIMIT,
            },
        }
        return TradeEvidence(
            tuple(contracts),
            features,
            observed,
            spot,
            average_range_pct=average_range_percent(history["bars"][underlying]),
            provenance=provenance,
        )
