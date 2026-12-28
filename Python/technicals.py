"""Technical indicators computed from OHLCV bars.

Wilder and exponential averages are seeded with a simple average, the convention charting platforms use, so values
agree with them even on short histories.
"""

import re

import numpy as np
import pandas as pd

SUPPORTED = (
    "SMA<n>, EMA<n>, RSI<n>, MACD.hist, ATR, ADX, ADX+DI, ADX-DI, Stoch.K, Stoch.D, CCI20, Mom, VWAP, "
    "open, high, low, close, volume, change"
)
MAX_LENGTH = 400


def _seeded(values: pd.Series, length: int, alpha: float) -> pd.Series:
    # A plain loop: scans call this thousands of times, where pandas' per-call overhead dominates.
    data = values.to_numpy(dtype=float)
    result = np.full(len(data), np.nan)
    present = np.flatnonzero(~np.isnan(data))
    if len(present) >= length:
        average = float(data[present[:length]].mean())
        result[present[length - 1]] = average
        for position, value in zip(present[length:].tolist(), data[present[length:]].tolist()):
            average += alpha * (value - average)
            result[position] = average
    return pd.Series(result, index=values.index)


def ema(values: pd.Series, length: int) -> pd.Series:
    return _seeded(values, length, 2 / (length + 1))


def wilder(values: pd.Series, length: int) -> pd.Series:
    return _seeded(values, length, 1 / length)


def rsi(close: pd.Series, length: int = 14) -> pd.Series:
    delta = close.diff()
    gain = wilder(delta.clip(lower=0), length)
    loss = wilder(-delta.clip(upper=0), length)
    # A flat series (no gains or losses) has no meaningful RSI and stays NaN.
    return 100 * gain / (gain + loss)


def macd(close: pd.Series) -> tuple[pd.Series, pd.Series]:
    line = ema(close, 12) - ema(close, 26)
    return line, ema(line, 9)


def bollinger(close: pd.Series, length: int = 20, width: float = 2) -> tuple[pd.Series, pd.Series]:
    middle = close.rolling(length).mean()
    spread = width * close.rolling(length).std(ddof=0)
    return middle - spread, middle + spread


def true_range(bars: pd.DataFrame) -> pd.Series:
    previous = bars["Close"].shift()
    ranges = [bars["High"] - bars["Low"], (bars["High"] - previous).abs(), (bars["Low"] - previous).abs()]
    return pd.concat(ranges, axis=1).max(axis=1)


def adx(bars: pd.DataFrame, length: int = 14) -> tuple[pd.Series, pd.Series, pd.Series]:
    """ADX, +DI and -DI."""
    up, down = bars["High"].diff(), -bars["Low"].diff()
    smoothed_range = wilder(true_range(bars).iloc[1:], length)
    plus = 100 * wilder(up.where((up > down) & (up > 0), 0).iloc[1:], length) / smoothed_range
    minus = 100 * wilder(down.where((down > up) & (down > 0), 0).iloc[1:], length) / smoothed_range
    return wilder(100 * (plus - minus).abs() / (plus + minus), length), plus, minus


def stochastic(bars: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    low, high = bars["Low"].rolling(14).min(), bars["High"].rolling(14).max()
    k = (100 * (bars["Close"] - low) / (high - low)).rolling(3).mean()
    return k, k.rolling(3).mean()


def cci(bars: pd.DataFrame, length: int = 20) -> pd.Series:
    typical = (bars["High"] + bars["Low"] + bars["Close"]) / 3
    average = typical.rolling(length).mean()
    deviation = typical.rolling(length).apply(lambda window: abs(window - window.mean()).mean(), raw=True)
    return (typical - average) / (0.015 * deviation)


def vwap(bars: pd.DataFrame) -> pd.Series:
    """Volume-weighted average price, restarting each day (each bar on daily and longer intervals)."""
    typical = (bars["High"] + bars["Low"] + bars["Close"]) / 3
    day = bars.index.date
    return (typical * bars["Volume"]).groupby(day).cumsum() / bars["Volume"].groupby(day).cumsum()


def named(bars: pd.DataFrame, name: str) -> pd.Series:
    """Look up an indicator by the names listed in SUPPORTED. Raises ValueError for anything else."""
    close = bars["Close"]
    match = re.fullmatch(r"(SMA|EMA|RSI)(\d{1,3})", name)
    if match and 2 <= int(match[2]) <= MAX_LENGTH:
        length = int(match[2])
        return {"SMA": lambda: close.rolling(length).mean(), "EMA": lambda: ema(close, length), "RSI": lambda: rsi(close, length)}[match[1]]()
    calculations = {
        "MACD.hist": lambda: macd(close)[0] - macd(close)[1],
        "ATR": lambda: wilder(true_range(bars), 14),
        "ADX": lambda: adx(bars)[0],
        "ADX+DI": lambda: adx(bars)[1],
        "ADX-DI": lambda: adx(bars)[2],
        "Stoch.K": lambda: stochastic(bars)[0],
        "Stoch.D": lambda: stochastic(bars)[1],
        "CCI20": lambda: cci(bars),
        "Mom": lambda: close.diff(10),
        "VWAP": lambda: vwap(bars),
        "change": lambda: close.pct_change() * 100,
        **{column.lower(): lambda column=column: bars[column] for column in ("Open", "High", "Low", "Close", "Volume")},
    }
    if name not in calculations:
        raise ValueError(f"Unsupported indicator {name}. Use one of: {SUPPORTED}")
    return calculations[name]()
