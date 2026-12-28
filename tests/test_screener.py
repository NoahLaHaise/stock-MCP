"""Offline tests: Yahoo is replaced by fixed quotes and price histories."""

import pandas as pd
import pytest

import screener as screener_module
from market_data import MarketDataError, NoDataError
from screener import PriceHistory, Screener

SESSIONS = pd.bdate_range(end="2026-03-06", periods=300)
TODAY = SESSIONS[-1]
NOON = int(pd.Timestamp("2026-03-06 12:00", tz="America/New_York").timestamp())


def quote(symbol, **changes):
    values = {
        "symbol": symbol,
        "longName": f"{symbol} Inc.",
        "quoteType": "EQUITY",
        "marketState": "REGULAR",
        "exchangeDataDelayedBy": 15,
        "regularMarketTime": NOON,
        "regularMarketPrice": 100.0,
        "regularMarketChange": 1.0,
        "regularMarketChangePercent": 1.0,
        "regularMarketOpen": 102.0,
        "regularMarketPreviousClose": 100.0,
        "regularMarketVolume": 1_000_000,
        "averageDailyVolume10Day": 500_000,
        "marketCap": 5_000_000_000,
        "fiftyDayAverage": 90.0,
        "twoHundredDayAverage": 110.0,
        "fiftyTwoWeekHigh": 125.0,
    }
    return values | changes


class FakeYahoo:
    def __init__(self):
        self.quotes = []
        self.histories = {}
        self.volumes = {}
        self.downloads = []
        self.queries = []

    def screen(self, query, sortField, sortAsc, size, offset):
        self.queries.append(query.to_dict())
        return {"total": len(self.quotes), "quotes": self.quotes[offset : offset + size]}

    def download(self, tickers, **_):
        self.downloads.append(list(tickers))
        flat = pd.Series(100.0, index=SESSIONS)
        closes = pd.DataFrame({t: self.histories.get(t, flat) for t in tickers})
        volumes = pd.DataFrame({t: self.volumes.get(t, flat * 5_000) for t in tickers})
        return pd.concat({"Close": closes, "Volume": volumes}, axis=1)

    def Ticker(self, symbol):
        yahoo = self

        class Ticker:
            info = {"sector": "Technology", "industry": "Software", "floatShares": 123}

            def history(self, **_):
                if symbol == "SPY":
                    return pd.DataFrame({"Close": 1.0}, index=SESSIONS[-20:].tz_localize("America/New_York"))
                return yahoo.histories.get(symbol, pd.DataFrame())

        return Ticker()


@pytest.fixture
def yahoo(monkeypatch):
    fake = FakeYahoo()
    for name in ("screen", "download", "Ticker"):
        monkeypatch.setattr(screener_module.yf, name, getattr(fake, name))
    monkeypatch.setattr(screener_module, "market_now", lambda: pd.Timestamp("2026-03-06 12:15", tz="America/New_York"))
    return fake


def symbols(result):
    return [mover.symbol for mover in result.results]


def test_only_common_stock_is_kept(yahoo):
    yahoo.quotes = [
        quote("AAA"),
        quote("BRK-B"),
        quote("BAC-PL"),
        quote("XYZ-WT"),
        quote("PDI", longName="PIMCO Dynamic Income Fund"),
        quote("METAM", longName="Meta Platforms Series A Mandatory Convertible Preferred Stock"),
        quote("NTEST", marketCap=None),
        quote("ETF", quoteType="ETF"),
    ]
    assert set(symbols(Screener().scan())) == {"AAA", "BRK-B"}


def test_each_quote_filter(yahoo):
    yahoo.quotes = [quote("BASE"), quote("OTHER", regularMarketPrice=20.0, regularMarketVolume=2_000_000, marketCap=1e9,
                    regularMarketChangePercent=-3.0, averageDailyVolume10Day=4_000_000)]
    yahoo.volumes["OTHER"] = pd.Series(4_000_000.0, index=SESSIONS)  # fmt: skip
    scan = Screener().scan
    assert set(symbols(scan())) == {"BASE", "OTHER"}
    for filters in (
        {"min_price": 50},
        {"min_market_cap": 2e9},
        {"min_dollar_volume": 50e6},
        {"min_relative_volume": 1},
        {"min_change_percent": 0},
        {"above_sma50": True},
        {"max_pct_below_52w_high": 25},
    ):
        assert symbols(scan(**filters)) == ["BASE"], filters
    for filters in ({"max_market_cap": 2e9}, {"min_volume": 1_500_000}, {"max_change_percent": 0}, {"above_sma50": False}):
        assert symbols(scan(**filters)) == ["OTHER"], filters


def test_sorting_limit_and_total(yahoo):
    yahoo.quotes = [quote(name, regularMarketChangePercent=change) for name, change in (("A", 1), ("B", 9), ("C", -5))]
    result = Screener().scan(limit=2)
    assert symbols(result) == ["B", "A"]
    assert result.total_matches == 3
    assert symbols(Screener().scan(ascending=True)) == ["C", "A", "B"]


def test_result_fields(yahoo):
    yahoo.quotes = [quote("AAA")]
    result = Screener().scan()
    mover = result.results[0]
    assert (result.session, result.trading_day, result.data_delay_minutes) == ("market", "2026-03-06", 15)
    assert result.as_of == "2026-03-06 12:00 EST"
    assert (mover.gap_percent, mover.relative_volume_10d, mover.dollar_volume) == (2.0, 2.0, 100_000_000)
    assert (mover.above_sma50, mover.above_sma200, mover.pct_from_52w_high) == (True, False, -20.0)
    assert (mover.sector, mover.industry, mover.float_shares) == ("Technology", "Software", 123)


def test_performance_uses_the_live_price_over_the_last_close_before_each_window(yahoo):
    closes = pd.Series(100.0, index=SESSIONS)
    closes[:"2026-02-27"] = 80.0
    closes[:"2025-12-31"] = 50.0
    closes[TODAY] = 1.0  # a partial bar for today must be ignored in favour of the quote
    yahoo.histories["AAA"] = closes
    yahoo.quotes = [quote("AAA", regularMarketPrice=120.0)]
    mover = Screener().scan(timeframe="1w").results[0]
    assert mover.perf_week_percent == mover.timeframe_change_percent == 50.0
    assert mover.perf_ytd_percent == 140.0


def test_relative_volume_excludes_the_current_session(yahoo, monkeypatch):
    volumes = pd.Series(100_000.0, index=SESSIONS)
    volumes[TODAY] = 1_000_000.0
    yahoo.volumes["SPIKE"] = volumes
    yahoo.quotes = [quote("SPIKE"), quote("CALM")]
    evening = pd.Timestamp("2026-03-06 20:00", tz="America/New_York")
    for now in (screener_module.market_now(), evening):
        monkeypatch.setattr(screener_module, "market_now", lambda now=now: now)
        result = Screener().scan(sort_by="relative_volume", min_relative_volume=1.5)
        assert [(mover.symbol, mover.relative_volume_10d) for mover in result.results] == [("SPIKE", 10.0), ("CALM", 2.0)]


def test_split_day_rescales_stored_closes(yahoo):
    yahoo.histories["AAA"] = pd.Series(1000.0, index=SESSIONS)  # quotes are already on the new 10:1 scale
    yahoo.quotes = [quote("AAA", regularMarketPrice=110.0)]
    assert Screener().scan(timeframe="1m").results[0].perf_month_percent == 10.0


def test_missing_history_leaves_fields_empty(yahoo):
    yahoo.histories["NEW"] = pd.Series(float("nan"), index=SESSIONS)
    yahoo.quotes = [quote("NEW")]
    mover = Screener().scan().results[0]
    assert mover.rsi is None and mover.perf_year_percent is None
    assert symbols(Screener().scan(min_rsi=1)) == []


def test_premarket_sort_uses_market_cap_floor_and_skips_stocks_without_premarket_trades(yahoo):
    yahoo.quotes = [quote("A", preMarketChangePercent=4.0), quote("B", preMarketChangePercent=7.0), quote("C")]
    result = Screener().scan(sort_by="premarket_change")
    assert symbols(result) == ["B", "A"]
    assert result.applied_filters == {"min_market_cap": 300_000_000}


def test_dollar_volume_floor_does_not_exclude_expensive_low_volume_stocks(yahoo):
    yahoo.quotes = [quote("AZO", regularMarketPrice=4000.0, regularMarketVolume=20_000)]
    assert symbols(Screener().scan()) == ["AZO"]
    either = yahoo.queries[0]["operands"][-1]
    assert either["operator"] == "OR"


def test_invalid_arguments(yahoo):
    for arguments in ({"timeframe": "2d"}, {"sort_by": "luck"}, {"min_dollar_volume": "lots"}):
        with pytest.raises(MarketDataError):
            Screener().scan(**arguments)
    with pytest.raises(NoDataError):
        Screener().scan()


def test_history_is_downloaded_once_per_session_and_survives_a_restart(yahoo, tmp_path, monkeypatch):
    yahoo.quotes = [quote("AAA")]
    monkeypatch.setattr(PriceHistory, "CHUNK", 1)
    first = Screener(tmp_path)
    first.scan()
    first.scan()
    restarted = Screener(tmp_path)
    assert restarted.scan().results == first.scan().results
    assert yahoo.downloads == [["AAA"]]


def test_failed_download_is_retried_after_a_pause(yahoo, monkeypatch):
    yahoo.quotes = [quote("AAA")]
    yahoo.histories["AAA"] = pd.Series(float("nan"), index=SESSIONS)
    market = Screener()
    market.scan()
    market.scan()
    assert len(yahoo.downloads) == 1
    del yahoo.histories["AAA"]
    monkeypatch.setattr(market._history, "_retry_at", {})
    assert market.scan().results[0].perf_year_percent == 0
    assert len(yahoo.downloads) == 2


def test_corrupt_history_file_is_ignored(yahoo, tmp_path):
    (tmp_path / "price_history.json").write_text("{broken")
    (tmp_path / "company_profiles.json").write_text("{broken")
    yahoo.quotes = [quote("AAA")]
    assert symbols(Screener(tmp_path).scan()) == ["AAA"]


def test_oversized_on_demand_download_is_refused(yahoo):
    yahoo.quotes = [quote(f"T{i}") for i in range(PriceHistory.MAX_ON_DEMAND + 1)]
    market = Screener()
    with pytest.raises(MarketDataError, match="still loading"):
        market.scan(min_rsi=70)
    assert yahoo.downloads == []
    market.refresh_history()
    market.scan(min_rsi=0)


def test_hourly_bars_merge_from_each_days_open():
    index = pd.DatetimeIndex([f"2026-03-0{d} {h}:30" for d in (5, 6) for h in ("09", "10", "11", "12", "13", "14", "15")])
    bars = pd.DataFrame({"Open": range(14), "High": range(14), "Low": range(14), "Close": range(14), "Volume": 1}, index=index)
    merged = Screener._merge_bars(bars, 4)
    assert [f"{t:%d %H:%M}" for t in merged.index] == ["05 09:30", "05 13:30", "06 09:30", "06 13:30"]
    assert list(merged["Close"]) == [3, 6, 10, 13]
    assert list(merged["Volume"]) == [4, 3, 4, 3]
