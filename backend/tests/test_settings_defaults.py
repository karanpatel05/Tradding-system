"""Settings that nothing read were removed (2026-12-27). A line for one of them may still be
in a user's settings file: whatever it says, it is ignored."""
import logging

import pytest

from app.config import Settings

REMOVED = """
    VIX_WAIT_POLL_SECONDS EMA_FAST EMA_SLOW EMA_ATR_LENGTH EMA_SLOPE_LR_LOOKBACK
    EMA_SLOPE_MIN EMA_SLOPE_LOOKBACK EMA_SIDEWAYS_MIN_SEP_ATR EMA_MAX_ENTRY_DISTANCE_ATR
    EMA_STOP_BUFFER_ATR EMA_RISK_REWARD EMA_ENTRY_EXPIRY_BARS EMA_MAX_TRADES_PER_DAY
    EMA_SLIPPAGE_PCT EMA_WATCHLIST_SIZE EMA_TREND_EMA_LENGTH EMA_MIN_ATR_PCT
    EMA_MIN_REL_VOLUME EMA_MIN_GAP_PCT EMA_MIN_AVG_VOLUME EMA_MIN_PRICE
    EMA_USE_PREMARKET_FILTER EMA_MIN_PREMARKET_VOLUME EMA_REGIME_FILTER XOVER_FAST
    XOVER_SLOW XOVER_ATR_LENGTH XOVER_VOL_AVG_WINDOW XOVER_VOL_MULTIPLIER
    XOVER_SLOPE_LOOKBACK XOVER_STOP_ATR_MULT XOVER_RISK_REWARD XOVER_USE_HTF_FILTER
    XOVER_HTF_FAST XOVER_HTF_SLOW XOVER_MIN_PRICE XOVER_MIN_AVG_VOLUME
    XOVER_MIN_REL_VOLUME XOVER_MIN_ATR_PCT XOVER_USE_RTH_FILTER
""".split()


def test_the_forty_are_gone():
    assert len(REMOVED) == 40
    assert not [n for n in REMOVED if n.lower() in Settings.model_fields]


@pytest.mark.parametrize("value", ["", "5", "true", "not a value"])
@pytest.mark.parametrize("how", ["file", "environment"])
def test_a_leftover_line_changes_nothing_and_logs_nothing(tmp_path, monkeypatch, caplog,
                                                          value, how):
    env = tmp_path / "settings.env"
    env.write_text("")
    before = Settings(_env_file=str(env)).model_dump()
    if how == "file":
        env.write_text("".join(f"{n}={value}\n" for n in REMOVED) + "MAX_STRATEGIES=7\n")
    else:
        for n in REMOVED:
            monkeypatch.setenv(n, value)
        monkeypatch.setenv("MAX_STRATEGIES", "7")
    with caplog.at_level(logging.DEBUG):
        after = Settings(_env_file=str(env)).model_dump()
    assert after == {**before, "max_strategies": 7}          # the lines around them still count
    assert not caplog.records
