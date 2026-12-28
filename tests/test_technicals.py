import numpy as np
import pandas as pd
import pytest

import technicals


@pytest.fixture
def bars():
    steps = np.random.default_rng(1).normal(0, 1, 300)
    close = pd.Series(100 + steps.cumsum(), index=pd.bdate_range("2025-01-01", periods=300))
    return pd.DataFrame({"Open": close.shift().fillna(100), "High": close + 1.5, "Low": close - 1.5, "Close": close, "Volume": 1000})


def reference_rsi(closes, length=14):
    """Wilder's RSI written as the textbook loop."""
    moves = np.diff(closes)
    gain, loss = np.clip(moves[:length], 0, None).mean(), np.clip(-moves[:length], 0, None).mean()
    for move in moves[length:]:
        gain = (gain * (length - 1) + max(move, 0)) / length
        loss = (loss * (length - 1) + max(-move, 0)) / length
    return 100 - 100 / (1 + gain / loss)


@pytest.mark.parametrize("count", [16, 40, 300])
def test_rsi_matches_wilders_method(bars, count):
    close = bars["Close"].head(count)
    assert technicals.rsi(close).iloc[-1] == pytest.approx(reference_rsi(close.to_numpy()))


def test_rsi_extremes():
    assert technicals.rsi(pd.Series(range(1, 40), dtype=float)).iloc[-1] == 100
    assert np.isnan(technicals.rsi(pd.Series([5.0] * 40)).iloc[-1])
    assert np.isnan(technicals.rsi(pd.Series([1.0, 2.0])).iloc[-1])


def test_ema_and_bollinger():
    assert technicals.ema(pd.Series([1.0, 2.0, 3.0, 4.0]), 3).tolist()[2:] == [2.0, 3.0]
    lower, upper = technicals.bollinger(pd.Series([1.0, 3.0] * 10))
    assert (lower.iloc[-1], upper.iloc[-1]) == (0.0, 4.0)


def test_every_advertised_indicator_works(bars):
    for name in technicals.SUPPORTED.replace("<n>", "50").split(", "):
        assert np.isfinite(technicals.named(bars, name).iloc[-1]), name


@pytest.mark.parametrize("name", ["", "SMA", "SMA1", "SMA999", "__class__", "Recommend.All"])
def test_unknown_indicators_are_rejected(bars, name):
    with pytest.raises(ValueError):
        technicals.named(bars, name)
