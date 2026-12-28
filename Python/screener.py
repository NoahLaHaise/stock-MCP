"""Stock screener and technical indicators built on Yahoo Finance.

Yahoo's screener returns a quote for every matching stock but can only filter on a few fields, so it is used to fetch
a broad candidate list and the remaining filters run here. RSI and multi-day performance need price history, which is
downloaded once per trading day and combined with the live price.
"""

import json
import logging
import re
import threading
import time
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pandas as pd
import yfinance as yf
from yfinance import EquityQuery

import technicals
from market_data import (
    DATE_FORMAT,
    DATETIME_FORMAT,
    RATIO_DIGITS,
    MarketDataError,
    NoDataError,
    to_int,
    to_number,
    to_price,
    to_text,
)
from models import Indicators, Mover, ScanResult

logger = logging.getLogger(__name__)
MARKET_TIMEZONE = "America/New_York"


def market_now() -> pd.Timestamp:
    return pd.Timestamp.now(tz=MARKET_TIMEZONE)


class TradingCalendar:
    """Recent trading sessions, read from SPY's daily bars so holidays need no calendar."""

    TTL_SECONDS = 600
    CLOSE = pd.Timedelta(hours=16, minutes=20)

    def __init__(self) -> None:
        self._sessions: list[pd.Timestamp] = []
        self._loaded_at = 0.0

    def sessions(self) -> list[pd.Timestamp]:
        if not self._sessions or time.monotonic() - self._loaded_at > self.TTL_SECONDS:
            bars = yf.Ticker("SPY").history(period="1mo", interval="1d")
            if bars.empty:
                raise NoDataError("Yahoo returned no recent trading sessions.")
            self._sessions = [day.tz_localize(None).normalize() for day in bars.index]
            self._loaded_at = time.monotonic()
        return self._sessions

    def last_completed(self) -> pd.Timestamp:
        now = market_now().tz_localize(None)
        return max(day for day in self.sessions() if day + self.CLOSE <= now)

    def before(self, day: pd.Timestamp) -> pd.Timestamp:
        return max(session for session in self.sessions() if session < day)


class PriceHistory:
    """A year of daily closes and recent volumes per ticker, downloaded at most once per trading day and saved to disk."""

    PERIOD = "15mo"
    CHUNK = 100
    THREADS = 8
    VOLUME_DAYS = 10
    RETRY_SECONDS = 600
    # A larger download would outlast the client's timeout, so it is left to the background refresh.
    MAX_ON_DEMAND = 300

    def __init__(self, path: Path | None, calendar: TradingCalendar) -> None:
        self._path = path
        self._calendar = calendar
        self._lock = threading.Lock()
        self._through: dict[str, pd.Timestamp] = {}
        self._closes: dict[str, pd.Series] = {}
        self._volumes: dict[str, pd.Series] = {}
        self._retry_at: dict[str, float] = {}
        self._load()

    def ensure(self, tickers: Iterable[str], through: pd.Timestamp, limit: int | None = MAX_ON_DEMAND) -> None:
        """Download the tickers whose stored history does not reach the given session."""
        missing = self._missing(tickers, through)
        if limit is not None and len(missing) > limit:
            raise MarketDataError(
                f"This scan needs price history for {len(missing)} more stocks, which is still loading (about two "
                "minutes after a restart). Retry shortly, or narrow it with min_market_cap, min_dollar_volume or sectors."
            )
        if not missing:
            return
        for start in range(0, len(missing), self.CHUNK):
            # Locked per chunk, so a scan needing a few stocks is not stuck behind the whole background refresh.
            with self._lock:
                chunk = self._missing(missing[start : start + self.CHUNK], through)
                if chunk:
                    self._download(chunk)
        # Rewriting the file takes seconds, so a handful of stocks fetched for one scan is only kept in memory.
        if len(missing) >= self.CHUNK:
            with self._lock:
                self._save()

    def closes(self, ticker: str) -> pd.Series | None:
        return self._closes.get(ticker)

    def average_volume(self, ticker: str, before: pd.Timestamp) -> float | None:
        """Mean volume of the 10 sessions before the given day."""
        volumes = self._volumes.get(ticker)
        if volumes is None:
            return None
        return volumes[volumes.index < before].tail(self.VOLUME_DAYS).mean()

    def _missing(self, tickers: Iterable[str], through: pd.Timestamp) -> list[str]:
        now = time.monotonic()
        return [
            ticker
            for ticker in tickers
            if self._through.get(ticker, pd.Timestamp.min) < through and self._retry_at.get(ticker, 0) <= now
        ]

    def _download(self, tickers: list[str]) -> None:
        completed = self._calendar.last_completed()
        # Closes are split-adjusted but not dividend-adjusted, so they line up with quoted prices.
        bars = yf.download(tickers, period=self.PERIOD, auto_adjust=False, progress=False, threads=self.THREADS)
        if bars is None or bars.empty:
            raise NoDataError("Yahoo returned no price history.")
        bars = bars[bars.index <= completed]
        closes, volumes = bars["Close"], bars["Volume"]
        for ticker in tickers:
            series = closes[ticker].dropna() if ticker in closes else pd.Series(dtype=float)
            if series.empty:
                # Either a passing failure or a stock without data: try again later, but not on every scan.
                self._retry_at[ticker] = time.monotonic() + self.RETRY_SECONDS
            else:
                self._closes[ticker] = series
                self._through[ticker] = completed
                # One extra, because the newest session may be the one being compared with the average.
                self._volumes[ticker] = volumes[ticker].dropna().tail(self.VOLUME_DAYS + 1)

    def _load(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            stored = json.loads(self._path.read_text())
            for ticker, entry in stored.items():
                index = pd.DatetimeIndex(entry["dates"])
                self._closes[ticker] = pd.Series(entry["closes"], index=index, dtype=float)
                self._volumes[ticker] = pd.Series(entry["volumes"], index=index[-len(entry["volumes"]) :], dtype=float)
                self._through[ticker] = pd.Timestamp(entry["through"])
        except (ValueError, KeyError, TypeError, AttributeError):
            logger.warning("Ignoring unreadable price history in %s", self._path)
            self._closes.clear()
            self._volumes.clear()
            self._through.clear()

    def _save(self) -> None:
        if self._path is None:
            return
        # Tickers that dropped out of the scans would otherwise accumulate forever.
        recent = max(self._through.values()) - pd.Timedelta(days=14)
        stored = {
            ticker: {
                "through": self._through[ticker].strftime(DATE_FORMAT),
                "dates": [day.strftime(DATE_FORMAT) for day in closes.index],
                "closes": [round(float(close), 4) for close in closes],
                "volumes": [int(volume) for volume in self._volumes[ticker]],
            }
            for ticker, closes in list(self._closes.items())
            if self._through[ticker] >= recent
        }
        temporary = self._path.with_suffix(".tmp")
        temporary.write_text(json.dumps(stored))
        temporary.replace(self._path)


class CompanyProfiles:
    """Sector, industry and float, which Yahoo's screener leaves out. They rarely change, so they are kept for a month."""

    TTL_SECONDS = 30 * 24 * 3600
    FIELDS = ("sector", "industry", "floatShares")

    def __init__(self, path: Path | None) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._profiles: dict[str, dict[str, Any]] = {}
        if path is not None and path.exists():
            try:
                self._profiles = json.loads(path.read_text())
            except ValueError:
                logger.warning("Ignoring unreadable company profiles in %s", path)

    def get(self, tickers: Sequence[str]) -> dict[str, dict[str, Any]]:
        expired = time.time() - self.TTL_SECONDS
        missing = [ticker for ticker in tickers if self._profiles.get(ticker, {}).get("fetched", 0) < expired]
        if missing:
            with ThreadPoolExecutor(max_workers=8) as pool:
                found = {ticker: profile for ticker, profile in zip(missing, pool.map(self._fetch, missing)) if profile}
            with self._lock:
                self._profiles.update(found)
                if found and self._path is not None:
                    temporary = self._path.with_suffix(".tmp")
                    temporary.write_text(json.dumps(self._profiles))
                    temporary.replace(self._path)
        return {ticker: self._profiles.get(ticker, {}) for ticker in tickers}

    def _fetch(self, ticker: str) -> dict[str, Any] | None:
        try:
            info = yf.Ticker(ticker).info
        except Exception as error:  # One company's profile must not fail the whole scan.
            logger.warning("No profile for %s: %s", ticker, error)
            return None
        return {**{field: info.get(field) for field in self.FIELDS}, "fetched": time.time()}


class Screener:
    """Market scans and technical indicators from Yahoo Finance data."""

    EXCHANGES = ("NMS", "NGM", "NCM", "NYQ")  # NASDAQ's three tiers and NYSE
    PAGE = 250
    MAX_RESULTS = 100
    QUOTE_TTL_SECONDS = 30
    DEFAULT_MIN_DOLLAR_VOLUME = 20_000_000
    PREMARKET_MIN_MARKET_CAP = 300_000_000
    REFRESH_CHECK_SECONDS = 900

    TIMEFRAMES = {
        "1d": None,
        "1w": pd.DateOffset(weeks=1),
        "1m": pd.DateOffset(months=1),
        "3m": pd.DateOffset(months=3),
        "ytd": None,
        "1y": pd.DateOffset(years=1),
    }
    SORT_FIELDS = {
        "relative_volume": "relative_volume",
        "dollar_volume": "dollar_volume",
        "volume": "regularMarketVolume",
        "gap": "gap",
        "premarket_change": "preMarketChangePercent",
        "market_cap": "marketCap",
        "rsi": "rsi",
    }
    SESSIONS = {"PRE": "pre_market", "REGULAR": "market", "POST": "post_market"}
    QUOTE_FIELDS = (
        "symbol", "longName", "shortName", "quoteType", "marketState", "exchangeDataDelayedBy", "regularMarketTime",
        "regularMarketPrice", "regularMarketChange", "regularMarketChangePercent", "regularMarketOpen",
        "regularMarketPreviousClose", "regularMarketVolume", "averageDailyVolume10Day", "marketCap",
        "fiftyDayAverage", "twoHundredDayAverage", "fiftyTwoWeekHigh", "preMarketChangePercent",
    )  # fmt: skip

    # Preferreds, warrants, units and rights carry a symbol suffix or say so in their name; closed-end funds are named so.
    NOT_COMMON_SYMBOL = re.compile(r"-(?:P.?|W[TS]?.?|UN?|RI?)$")
    NOT_COMMON_NAME = re.compile(r"\b(?:Fund|Funds|Preferred|Preference Shares|Warrants?|Mandatory Convertible|Notes due)\b", re.I)

    # interval -> (Yahoo interval, history to download, bars to merge into one)
    INTERVALS = {
        "1m": ("1m", "5d", 1),
        "5m": ("5m", "1mo", 1),
        "15m": ("15m", "1mo", 1),
        "30m": ("30m", "1mo", 1),
        "1h": ("60m", "6mo", 1),
        "2h": ("60m", "1y", 2),
        "4h": ("60m", "2y", 4),
        "1d": ("1d", "5y", 1),
        "1wk": ("1wk", "10y", 1),
        "1mo": ("1mo", "max", 1),
    }

    def __init__(self, state_dir: Path | None = None) -> None:
        self._calendar = TradingCalendar()
        self._history = PriceHistory(state_dir / "price_history.json" if state_dir else None, self._calendar)
        self._profiles = CompanyProfiles(state_dir / "company_profiles.json" if state_dir else None)
        self._quotes: dict[str, tuple[float, pd.DataFrame]] = {}

    # ---- Scanning ----------------------------------------------------------

    def scan(
        self,
        timeframe: str = "1d",
        sort_by: str = "change",
        ascending: bool = False,
        min_change_percent: float | None = None,
        max_change_percent: float | None = None,
        min_price: float | None = None,
        min_market_cap: float | None = None,
        max_market_cap: float | None = None,
        min_dollar_volume: float | str | None = "auto",
        min_volume: int | None = None,
        min_relative_volume: float | None = None,
        sectors: Sequence[str] | None = None,
        min_rsi: float | None = None,
        max_rsi: float | None = None,
        above_sma50: bool | None = None,
        above_sma200: bool | None = None,
        max_pct_below_52w_high: float | None = None,
        limit: int = 25,
    ) -> ScanResult:
        if timeframe not in self.TIMEFRAMES:
            raise MarketDataError(f"Unsupported timeframe {timeframe}. Use one of: {', '.join(self.TIMEFRAMES)}")
        if sort_by != "change" and sort_by not in self.SORT_FIELDS:
            raise MarketDataError(f"Unsupported sort_by {sort_by}. Use one of: change, {', '.join(self.SORT_FIELDS)}")
        if min_dollar_volume == "auto":
            if sort_by == "premarket_change":
                min_dollar_volume = None
                min_market_cap = self.PREMARKET_MIN_MARKET_CAP if min_market_cap is None else min_market_cap
            else:
                min_dollar_volume = self.DEFAULT_MIN_DOLLAR_VOLUME
        elif isinstance(min_dollar_volume, str):
            raise MarketDataError('min_dollar_volume must be a number, null, or "auto".')
        limit = max(1, min(limit, self.MAX_RESULTS))

        quotes = self._candidates(min_price, min_market_cap, max_market_cap, min_dollar_volume, min_volume, sectors)
        if quotes.empty:
            raise NoDataError("Yahoo returned no stocks for these filters.")
        latest = quotes.loc[quotes["regularMarketTime"].idxmax()]
        price = quotes["regularMarketPrice"]
        rows = quotes[
            self._between(price, min_price, None)
            & self._between(quotes["marketCap"], min_market_cap, max_market_cap)
            & self._between(quotes["dollar_volume"], min_dollar_volume, None)
            & self._between(quotes["regularMarketVolume"], min_volume, None)
            & self._side_of(price, quotes["fiftyDayAverage"], above_sma50)
            & self._side_of(price, quotes["twoHundredDayAverage"], above_sma200)
            & self._between(quotes["pct_from_high"], None if max_pct_below_52w_high is None else -max_pct_below_52w_high, None)
        ]

        change_field = "regularMarketChangePercent" if timeframe == "1d" else f"perf_{timeframe}"
        sort_field = change_field if sort_by == "change" else self.SORT_FIELDS[sort_by]
        filters_change = min_change_percent is not None or max_change_percent is not None
        filters_rsi = min_rsi is not None or max_rsi is not None
        if timeframe == "1d":
            rows = rows[self._between(rows[change_field], min_change_percent, max_change_percent)]
        needs_history = (
            filters_rsi
            or min_relative_volume is not None
            or sort_by in ("rsi", "relative_volume")
            or (timeframe != "1d" and (filters_change or sort_by == "change"))
        )
        if needs_history:
            rows = self._with_history(rows)
            rows = rows[
                self._between(rows["rsi"], min_rsi, max_rsi)
                & self._between(rows["relative_volume"], min_relative_volume, None)
                & self._between(rows[change_field], min_change_percent, max_change_percent)
            ]
        rows = rows[rows[sort_field].notna()].sort_values(sort_field, ascending=ascending, kind="stable")
        total = len(rows)
        rows = rows.head(limit)
        if not needs_history:
            rows = self._with_history(rows)
        profiles = self._profiles.get(list(rows.index))

        applied_filters = {
            "min_price": min_price,
            "min_change_percent": min_change_percent,
            "max_change_percent": max_change_percent,
            "min_market_cap": min_market_cap,
            "max_market_cap": max_market_cap,
            "min_dollar_volume": min_dollar_volume,
            "min_volume": min_volume,
            "min_relative_volume": min_relative_volume,
            "sectors": list(sectors) if sectors else None,
            "min_rsi": min_rsi,
            "max_rsi": max_rsi,
            "above_sma50": above_sma50,
            "above_sma200": above_sma200,
            "max_pct_below_52w_high": max_pct_below_52w_high,
        }
        updated = self._market_time(latest["regularMarketTime"])
        return ScanResult(
            as_of=updated.strftime(DATETIME_FORMAT),
            session=self.SESSIONS.get(latest["marketState"], "out_of_session"),
            trading_day=updated.strftime(DATE_FORMAT),
            data_delay_minutes=to_int(quotes["exchangeDataDelayedBy"].max()),
            total_matches=total,
            timeframe=timeframe,
            sort_by=sort_by,
            ascending=ascending,
            applied_filters={name: value for name, value in applied_filters.items() if value is not None},
            results=[self._mover(row, change_field, profiles[symbol]) for symbol, row in rows.iterrows()],
        )

    def keep_history_fresh(self) -> threading.Thread:
        """Download price history for actively traded stocks after every close, in a background thread."""

        def refresh() -> None:
            while True:
                try:
                    self.refresh_history()
                except Exception:  # Keep the thread alive; the next check retries.
                    logger.exception("Price history refresh failed")
                time.sleep(self.REFRESH_CHECK_SECONDS)

        thread = threading.Thread(target=refresh, name="price-history", daemon=True)
        thread.start()
        return thread

    def refresh_history(self) -> None:
        # Below the scanner's default floor, so names that become active during the day are usually covered.
        active = self._candidates(5, None, None, self.DEFAULT_MIN_DOLLAR_VOLUME / 2, None, None)
        active = active[active["dollar_volume"] >= self.DEFAULT_MIN_DOLLAR_VOLUME / 2]
        self._history.ensure(active.index, self._calendar.last_completed(), limit=None)

    def _candidates(
        self,
        min_price: float | None,
        min_market_cap: float | None,
        max_market_cap: float | None,
        min_dollar_volume: float | None,
        min_volume: int | None,
        sectors: Sequence[str] | None,
    ) -> pd.DataFrame:
        """Quotes for every common stock that could pass the filters Yahoo understands."""
        clauses = [EquityQuery("eq", ["region", "us"]), self._one_of("exchange", self.EXCHANGES)]
        if min_price is not None:
            clauses.append(EquityQuery("gte", ["intradayprice", min_price]))
        if min_market_cap is not None:
            clauses.append(EquityQuery("gte", ["intradaymarketcap", min_market_cap]))
        if max_market_cap is not None:
            clauses.append(EquityQuery("lte", ["intradaymarketcap", max_market_cap]))
        if min_volume is not None:
            clauses.append(EquityQuery("gte", ["dayvolume", min_volume]))
        if min_dollar_volume:
            # Yahoo cannot filter on price x volume. Below $200 a share, reaching the floor takes at least floor/200 shares.
            split = 200
            enough_shares = EquityQuery("gte", ["dayvolume", min_dollar_volume / split])
            clauses.append(EquityQuery("or", [enough_shares, EquityQuery("gte", ["intradayprice", split])]))
        if sectors:
            clauses.append(self._one_of("sector", sectors))
        query = EquityQuery("and", clauses)

        key = json.dumps(query.to_dict(), sort_keys=True)
        cached = self._quotes.get(key)
        if cached and time.monotonic() - cached[0] < self.QUOTE_TTL_SECONDS:
            return cached[1]
        quotes = self._prepare(self._fetch(query))
        self._quotes = {
            other: entry for other, entry in list(self._quotes.items()) if time.monotonic() - entry[0] < self.QUOTE_TTL_SECONDS
        }
        self._quotes[key] = (time.monotonic(), quotes)
        return quotes

    def _fetch(self, query: EquityQuery) -> list[dict[str, Any]]:
        quotes: list[dict[str, Any]] = []
        offset = 0
        while True:
            page = yf.screen(query, sortField="intradaymarketcap", sortAsc=False, size=self.PAGE, offset=offset)
            quotes += page.get("quotes", [])
            offset += self.PAGE
            if not page.get("quotes") or offset >= page.get("total", 0):
                return quotes

    @classmethod
    def _prepare(cls, quotes: list[dict[str, Any]]) -> pd.DataFrame:
        table = pd.DataFrame(quotes, columns=list(cls.QUOTE_FIELDS)).drop_duplicates("symbol").set_index("symbol")
        text = ["longName", "shortName", "quoteType", "marketState"]
        numeric = [column for column in table.columns if column not in text]
        table[numeric] = table[numeric].apply(pd.to_numeric, errors="coerce")
        names = table["longName"].fillna("") + " " + table["shortName"].fillna("")
        # Exchange test symbols and Nasdaq-listed preferreds have no market cap.
        table = table[
            (table["quoteType"] == "EQUITY")
            & table["marketCap"].notna()
            & table["regularMarketPrice"].notna()
            & table["regularMarketTime"].notna()
            & ~table.index.str.contains(cls.NOT_COMMON_SYMBOL)
            & ~names.str.contains(cls.NOT_COMMON_NAME)
        ].copy()
        price, volume = table["regularMarketPrice"], table["regularMarketVolume"]
        table["dollar_volume"] = price * volume
        table["gap"] = (table["regularMarketOpen"] / table["regularMarketPreviousClose"] - 1) * 100
        table["pct_from_high"] = (price / table["fiftyTwoWeekHigh"] - 1) * 100
        return table

    def _with_history(self, rows: pd.DataFrame) -> pd.DataFrame:
        """Add RSI, relative volume and performance columns."""
        columns = ["rsi", "relative_volume", "perf_1w", "perf_1m", "perf_3m", "perf_ytd", "perf_1y"]
        if rows.empty:
            return rows.assign(**{column: pd.Series(dtype=float) for column in columns})
        completed = self._calendar.last_completed()
        newest = self._market_time(rows["regularMarketTime"].max()).tz_localize(None).normalize()
        self._history.ensure(rows.index, completed if newest > completed else self._calendar.before(newest))
        computed = [self._from_history(symbol, row) for symbol, row in rows.iterrows()]
        return rows.join(pd.DataFrame(computed, index=rows.index, columns=columns, dtype=float))

    def _from_history(self, symbol: str, quote: pd.Series) -> dict[str, float]:
        """RSI, relative volume and percent changes from the stored history plus the live quote."""
        closes = self._history.closes(symbol)
        if closes is None:
            return {}
        day = self._market_time(quote["regularMarketTime"]).tz_localize(None).normalize()
        closes = closes[closes.index < day]
        if closes.empty:
            return {}
        # On the day of a split, stored closes are still on the old scale while the quoted previous close is not.
        scale = quote["regularMarketPreviousClose"] / closes.iloc[-1]
        if abs(scale - 1) > 0.02:
            closes = closes * scale
        price = quote["regularMarketPrice"]
        result = {"rsi": technicals.rsi(pd.concat([closes, pd.Series([price], index=[day])])).iloc[-1]}
        starts = {f"perf_{name}": day - offset for name, offset in self.TIMEFRAMES.items() if offset is not None}
        # Yahoo's own 10-day average includes the current session after the close, which hides volume spikes.
        average = self._history.average_volume(symbol, day)
        if average:
            result["relative_volume"] = quote["regularMarketVolume"] / average
        starts["perf_ytd"] = pd.Timestamp(day.year - 1, 12, 31)
        for name, start in starts.items():
            earlier = closes[closes.index <= start]
            if not earlier.empty:
                result[name] = (price / earlier.iloc[-1] - 1) * 100
        return result

    @staticmethod
    def _one_of(field: str, values: Sequence[str]) -> EquityQuery:
        return EquityQuery("is-in", [field, *values])

    @staticmethod
    def _between(values: pd.Series, low: float | None, high: float | None) -> pd.Series:
        keep = pd.Series(True, index=values.index)
        if low is not None:
            keep &= values >= low
        if high is not None:
            keep &= values <= high
        return keep

    @staticmethod
    def _side_of(price: pd.Series, average: pd.Series, above: bool | None) -> pd.Series:
        if above is None:
            return pd.Series(True, index=price.index)
        return price > average if above else price < average

    @staticmethod
    def _market_time(epoch_seconds: float) -> pd.Timestamp:
        return pd.Timestamp(epoch_seconds, unit="s", tz="UTC").tz_convert(MARKET_TIMEZONE)

    @staticmethod
    def _mover(row: pd.Series, change_field: str, profile: dict[str, Any]) -> Mover:
        price = row["regularMarketPrice"]
        sma50, sma200 = row["fiftyDayAverage"], row["twoHundredDayAverage"]
        return Mover(
            symbol=str(row.name),
            name=to_text(row["longName"]) or to_text(row["shortName"]),
            sector=to_text(profile.get("sector")),
            industry=to_text(profile.get("industry")),
            price=to_price(price),
            change_percent=to_number(row["regularMarketChangePercent"]),
            change_abs=to_price(row["regularMarketChange"]),
            timeframe_change_percent=to_number(row[change_field]),
            gap_percent=to_number(row["gap"]),
            premarket_change_percent=to_number(row["preMarketChangePercent"]),
            perf_week_percent=to_number(row["perf_1w"]),
            perf_month_percent=to_number(row["perf_1m"]),
            perf_3m_percent=to_number(row["perf_3m"]),
            perf_ytd_percent=to_number(row["perf_ytd"]),
            perf_year_percent=to_number(row["perf_1y"]),
            volume=to_int(row["regularMarketVolume"]),
            dollar_volume=to_int(row["dollar_volume"]),
            average_volume_10d=to_int(row["averageDailyVolume10Day"]),
            relative_volume_10d=to_number(row["relative_volume"]),
            float_shares=to_int(profile.get("floatShares")),
            market_cap=to_int(row["marketCap"]),
            rsi=to_number(row["rsi"]),
            pct_from_52w_high=to_number(row["pct_from_high"]),
            above_sma50=None if pd.isna(sma50) else bool(price > sma50),
            above_sma200=None if pd.isna(sma200) else bool(price > sma200),
        )

    # ---- Indicators --------------------------------------------------------

    def indicators(self, ticker: str, interval: str = "1d", additional: Sequence[str] = ()) -> Indicators:
        if interval not in self.INTERVALS:
            raise MarketDataError(f"Unsupported interval {interval}. Use one of: {', '.join(self.INTERVALS)}")
        yahoo_interval, period, merge = self.INTERVALS[interval]
        bars = yf.Ticker(ticker).history(period=period, interval=yahoo_interval, auto_adjust=False, actions=False)
        bars = bars.dropna(subset=["Close"]) if not bars.empty else bars
        if bars.empty:
            raise NoDataError(f"No indicator data for {ticker}.")
        if merge > 1:
            bars = self._merge_bars(bars, merge)
        close = bars["Close"]
        macd, signal = technicals.macd(close)
        lower, upper = technicals.bollinger(close)
        try:
            extra = {name: to_number(technicals.named(bars, name).iloc[-1], RATIO_DIGITS) for name in additional}
        except ValueError as error:
            raise MarketDataError(str(error)) from None
        return Indicators(
            ticker=ticker,
            interval=interval,
            rsi=to_number(technicals.rsi(close).iloc[-1]),
            macd=to_number(macd.iloc[-1]),
            macd_signal=to_number(signal.iloc[-1]),
            bollinger_lower=to_number(lower.iloc[-1]),
            bollinger_upper=to_number(upper.iloc[-1]),
            additional=extra,
        )

    @staticmethod
    def _merge_bars(bars: pd.DataFrame, size: int) -> pd.DataFrame:
        """Merge hourly bars into longer ones that start at each day's open, as chart platforms do."""
        day = pd.Series(bars.index.date, index=bars.index)
        block = day.groupby(day).cumcount() // size
        first = pd.Series(bars.index, index=bars.index).groupby([day, block]).transform("first")
        rules = {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
        return bars.groupby(pd.DatetimeIndex(first)).agg(rules)
