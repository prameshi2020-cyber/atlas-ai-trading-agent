"""Settings contract: both configuration backends must agree.

app.config.settings has a pydantic-settings implementation and a dependency-free
fallback used only when pydantic-settings is not importable. This module loads
the source file under private module names -- once per backend -- so the
process-wide ``settings`` singleton is never touched, and asserts identical
behaviour from both.

Contract
- invalid configuration fails fast (ValueError); it is never silently replaced
  by a default, not even at import time
- SYMBOLS: comma separated, trimmed, upper-cased, de-duplicated (order kept)
- DEBUG: 1/0, true/false, yes/no, on/off, case-insensitive
- MARKET_POLL_INTERVAL_SECONDS: integer > 0
- CLAUDE_MODEL / ENVIRONMENT: stripped, non-empty
- DEFER_EXECUTION: same boolean forms as DEBUG; defaults to False and is never
  silently enabled
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "app" / "config" / "settings.py"
ENV_KEYS = (
    "ENVIRONMENT",
    "DEBUG",
    "MARKET_POLL_INTERVAL_SECONDS",
    "SYMBOLS",
    "TIMEFRAME",
    "CLAUDE_MODEL",
    "DEFER_EXECUTION",
    "BINANCE_BASE_URL",
    "MARKET_DATA_PROVIDER",
    "GATEIO_BASE_URL",
    "RISK_PER_TRADE",
    "MAXIMUM_POSITION_PCT",
    "DAILY_LOSS_LIMIT_PCT",
    "MAX_DRAWDOWN_PCT",
    "MAX_CONCURRENT_POSITIONS",
    "MINIMUM_POSITION_SIZE",
    "PAPER_FEE_RATE",
    "STRATEGY_FAST_PERIOD",
    "STRATEGY_SLOW_PERIOD",
    "STRATEGY_ATR_PERIOD",
    "STRATEGY_MINIMUM_ATR",
    "STOP_ATR_MULTIPLIER",
)
BACKENDS = ("pydantic-settings", "fallback")


def _load(name: str, *, backend: str, monkeypatch):
    if backend == "fallback":
        monkeypatch.setitem(sys.modules, "pydantic_settings", None)  # makes the import raise ImportError
    spec = importlib.util.spec_from_file_location(name, SOURCE)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(params=BACKENDS, ids=BACKENDS)
def make_settings(request, monkeypatch):
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    module = _load(f"_settings_under_test_{request.param.replace('-', '_')}", backend=request.param, monkeypatch=monkeypatch)

    def factory(**env: str):
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        return module.Settings(_env_file=None)  # never consult a developer's .env in tests

    factory.module = module
    factory.backend = request.param
    return factory


# --- backends -----------------------------------------------------------------


def test_real_module_uses_pydantic_backend_in_this_environment():
    import app.config.settings as real

    assert real.SETTINGS_BACKEND == "pydantic-settings"


def test_fixture_exercises_the_requested_backend(make_settings):
    assert make_settings.module.SETTINGS_BACKEND == make_settings.backend


def test_isolated_loads_never_replace_the_process_singleton(make_settings):
    import app.config.settings as real

    make_settings(SYMBOLS="XRPUSDT")

    assert sys.modules["app.config.settings"] is real
    assert make_settings.module is not real


def test_invalid_environment_fails_fast_at_import_instead_of_falling_back(monkeypatch):
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MARKET_POLL_INTERVAL_SECONDS", "not-a-number")

    with pytest.raises(ValueError):
        _load("_settings_fail_fast", backend="pydantic-settings", monkeypatch=monkeypatch)


# --- defaults -----------------------------------------------------------------


def test_defaults_are_identical_across_backends(make_settings):
    s = make_settings()

    assert s.environment == "development"
    assert s.debug is True
    assert s.market_poll_interval_seconds == 60
    assert s.symbols == ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    assert s.timeframe == "1m"
    assert s.timeframe == make_settings.module.DEFAULT_TIMEFRAME
    assert s.claude_model == make_settings.module.DEFAULT_CLAUDE_MODEL
    assert s.defer_execution is False
    assert s.binance_base_url == "https://api.binance.us"
    assert s.market_data_provider == "binance"
    assert s.gateio_base_url == "https://api.gateio.ws"
    assert s.risk_per_trade == 0.01
    assert s.maximum_position_pct == 1.0
    assert s.daily_loss_limit_pct == 0.03
    assert s.max_drawdown_pct == 0.10
    assert s.max_concurrent_positions == 1
    assert s.minimum_position_size == 0.0
    assert s.paper_fee_rate == 0.001
    assert s.strategy_fast_period == 3
    assert s.strategy_slow_period == 5
    assert s.strategy_atr_period == 3
    assert s.strategy_minimum_atr == 0.0
    assert s.stop_atr_multiplier == 1.5


# --- SYMBOLS ------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        (" btcusdt, ETHUSDT ,,solusdt,BTCUSDT ", ["BTCUSDT", "ETHUSDT", "SOLUSDT"]),
        ("XRPUSDT", ["XRPUSDT"]),
    ],
)
def test_symbols_are_trimmed_uppercased_and_deduplicated(make_settings, raw, expected):
    assert make_settings(SYMBOLS=raw).symbols == expected


@pytest.mark.parametrize("raw", ["", "   ", ",,,", '["BTCUSDT","ETHUSDT"]', "BTC-USDT", "BTC USDT"])
def test_invalid_symbols_are_rejected_not_defaulted(make_settings, raw):
    with pytest.raises(ValueError):
        make_settings(SYMBOLS=raw)


# --- DEBUG ----------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", "Yes", "on"])
def test_debug_truthy_forms(make_settings, raw):
    assert make_settings(DEBUG=raw).debug is True


@pytest.mark.parametrize("raw", ["0", "false", "No", "OFF"])
def test_debug_falsy_forms(make_settings, raw):
    assert make_settings(DEBUG=raw).debug is False


@pytest.mark.parametrize("raw", ["maybe", "2", ""])
def test_debug_rejects_unknown_forms(make_settings, raw):
    with pytest.raises(ValueError):
        make_settings(DEBUG=raw)


# --- DEFER_EXECUTION --------------------------------------------------------------


def test_defer_execution_defaults_to_false_in_the_real_settings_module():
    import app.config.settings as real

    assert real.DEFAULT_DEFER_EXECUTION is False


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", "Yes", "on"])
def test_defer_execution_truthy_forms(make_settings, raw):
    assert make_settings(DEFER_EXECUTION=raw).defer_execution is True


@pytest.mark.parametrize("raw", ["0", "false", "No", "OFF"])
def test_defer_execution_falsy_forms(make_settings, raw):
    assert make_settings(DEFER_EXECUTION=raw).defer_execution is False


@pytest.mark.parametrize("raw", ["maybe", "2", "", "enabled"])
def test_defer_execution_rejects_unknown_forms_instead_of_enabling(make_settings, raw):
    with pytest.raises(ValueError):
        make_settings(DEFER_EXECUTION=raw)


# --- MARKET_POLL_INTERVAL_SECONDS -------------------------------------------------


@pytest.mark.parametrize("raw, expected", [("30", 30), ("1", 1), (" 45 ", 45)])
def test_poll_interval_parses_positive_integers(make_settings, raw, expected):
    assert make_settings(MARKET_POLL_INTERVAL_SECONDS=raw).market_poll_interval_seconds == expected


@pytest.mark.parametrize("raw", ["0", "-5", "abc", "1.5", "", "true"])
def test_poll_interval_rejects_non_positive_or_non_integer(make_settings, raw):
    with pytest.raises(ValueError):
        make_settings(MARKET_POLL_INTERVAL_SECONDS=raw)


# --- TIMEFRAME ------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("1m", "1m"),
        ("5m", "5m"),
        (" 5M ", "5m"),
        ("15m", "15m"),
        ("30m", "30m"),
        ("1h", "1h"),
        (" 1H ", "1h"),
        ("4h", "4h"),
        ("1d", "1d"),
        (" 1D ", "1d"),
    ],
)
def test_timeframe_parses_supported_values(make_settings, raw, expected):
    assert make_settings(TIMEFRAME=raw).timeframe == expected


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "2m", "3m", "60m", "1w", "5", "m5", "5min", "60s", "-5m", "5m30", "abc"],
)
def test_timeframe_rejects_unsupported_values(make_settings, raw):
    with pytest.raises(ValueError):
        make_settings(TIMEFRAME=raw)


# --- CLAUDE_MODEL / ENVIRONMENT -----------------------------------------------------


def test_claude_model_is_stripped(make_settings):
    assert make_settings(CLAUDE_MODEL="  claude-x  ").claude_model == "claude-x"


@pytest.mark.parametrize("raw", ["", "   "])
def test_empty_claude_model_is_rejected(make_settings, raw):
    with pytest.raises(ValueError):
        make_settings(CLAUDE_MODEL=raw)


def test_environment_is_passed_through(make_settings):
    assert make_settings(ENVIRONMENT="production").environment == "production"


def test_empty_environment_is_rejected(make_settings):
    with pytest.raises(ValueError):
        make_settings(ENVIRONMENT="   ")


# --- BINANCE_BASE_URL ---------------------------------------------------------------


def test_binance_base_url_is_trimmed_and_trailing_slash_stripped(make_settings):
    s = make_settings(BINANCE_BASE_URL="  https://data-api.binance.vision///  ")
    assert s.binance_base_url == "https://data-api.binance.vision"


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "api.binance.us",
        "ftp://api.binance.us",
        "https://",
        "https://api.binance.us/bad path",
    ],
)
def test_invalid_binance_base_url_is_rejected(make_settings, raw):
    with pytest.raises(ValueError):
        make_settings(BINANCE_BASE_URL=raw)


# --- MARKET_DATA_PROVIDER & GATEIO_BASE_URL -----------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("binance", "binance"),
        ("  GateIO  ", "gateio"),
        ("GATEIO", "gateio"),
    ],
)
def test_market_data_provider_is_normalized(make_settings, raw, expected):
    s = make_settings(MARKET_DATA_PROVIDER=raw)
    assert s.market_data_provider == expected


@pytest.mark.parametrize("raw", ["", "   ", "kraken", "coingecko", "123"])
def test_invalid_market_data_provider_is_rejected(make_settings, raw):
    with pytest.raises(ValueError):
        make_settings(MARKET_DATA_PROVIDER=raw)


def test_gateio_base_url_is_trimmed_and_trailing_slash_stripped(make_settings):
    s = make_settings(GATEIO_BASE_URL="  https://api.gateio.ws///  ")
    assert s.gateio_base_url == "https://api.gateio.ws"


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "api.gateio.ws",
        "ftp://api.gateio.ws",
        "https://",
        "https://api.gateio.ws/bad path",
    ],
)
def test_invalid_gateio_base_url_is_rejected(make_settings, raw):
    with pytest.raises(ValueError):
        make_settings(GATEIO_BASE_URL=raw)


# --- RISK & PAPER FEE SETTINGS ------------------------------------------------------


def test_risk_and_fee_settings_parse_valid_values(make_settings):
    s = make_settings(
        RISK_PER_TRADE=" 0.02 ",
        MAXIMUM_POSITION_PCT="0.25",
        DAILY_LOSS_LIMIT_PCT="0.05",
        MAX_DRAWDOWN_PCT="0.15",
        MAX_CONCURRENT_POSITIONS="3",
        MINIMUM_POSITION_SIZE="0.001",
        PAPER_FEE_RATE="0.0005",
    )

    assert s.risk_per_trade == 0.02
    assert s.maximum_position_pct == 0.25
    assert s.daily_loss_limit_pct == 0.05
    assert s.max_drawdown_pct == 0.15
    assert s.max_concurrent_positions == 3
    assert s.minimum_position_size == 0.001
    assert s.paper_fee_rate == 0.0005


def test_zero_fee_rate_and_unit_position_pct_are_accepted(make_settings):
    s = make_settings(
        MAXIMUM_POSITION_PCT="1.0",
        MINIMUM_POSITION_SIZE="0",
        PAPER_FEE_RATE="0",
    )

    assert s.maximum_position_pct == 1.0
    assert s.minimum_position_size == 0.0
    assert s.paper_fee_rate == 0.0


@pytest.mark.parametrize(
    "env_key",
    [
        "RISK_PER_TRADE",
        "MAXIMUM_POSITION_PCT",
        "DAILY_LOSS_LIMIT_PCT",
        "MAX_DRAWDOWN_PCT",
    ],
)
@pytest.mark.parametrize("raw", ["0", "-0.01", "1.01", "2", "nan", "inf", "-inf", "", "   ", "true", "abc"])
def test_invalid_ratio_risk_settings_are_rejected(make_settings, env_key, raw):
    with pytest.raises(ValueError):
        make_settings(**{env_key: raw})


@pytest.mark.parametrize("raw", ["0", "-1", "1.5", "abc", "", "   ", "true"])
def test_invalid_max_concurrent_positions_is_rejected(make_settings, raw):
    with pytest.raises(ValueError):
        make_settings(MAX_CONCURRENT_POSITIONS=raw)


@pytest.mark.parametrize(
    "env_key",
    ["MINIMUM_POSITION_SIZE", "PAPER_FEE_RATE"],
)
@pytest.mark.parametrize("raw", ["-0.0001", "-1", "nan", "inf", "-inf", "", "   ", "false", "abc"])
def test_invalid_non_negative_float_settings_are_rejected(make_settings, env_key, raw):
    with pytest.raises(ValueError):
        make_settings(**{env_key: raw})


# --- STRATEGY & STOP POLICY SETTINGS ------------------------------------------------


def test_strategy_and_stop_settings_parse_valid_values(make_settings):
    s = make_settings(
        STRATEGY_FAST_PERIOD=" 9 ",
        STRATEGY_SLOW_PERIOD="21",
        STRATEGY_ATR_PERIOD="14",
        STRATEGY_MINIMUM_ATR="0.25",
        STOP_ATR_MULTIPLIER="2.5",
    )

    assert s.strategy_fast_period == 9
    assert s.strategy_slow_period == 21
    assert s.strategy_atr_period == 14
    assert s.strategy_minimum_atr == 0.25
    assert s.stop_atr_multiplier == 2.5


@pytest.mark.parametrize(
    "fast_raw, slow_raw",
    [
        ("5", "5"),
        ("8", "5"),
        ("21", "9"),
    ],
)
def test_strategy_fast_period_must_be_smaller_than_slow_period(make_settings, fast_raw, slow_raw):
    with pytest.raises(ValueError):
        make_settings(STRATEGY_FAST_PERIOD=fast_raw, STRATEGY_SLOW_PERIOD=slow_raw)


@pytest.mark.parametrize(
    "env_key, raw",
    [
        ("STRATEGY_FAST_PERIOD", "0"),
        ("STRATEGY_FAST_PERIOD", "-2"),
        ("STRATEGY_FAST_PERIOD", "1.5"),
        ("STRATEGY_FAST_PERIOD", "true"),
        ("STRATEGY_SLOW_PERIOD", "1"),
        ("STRATEGY_SLOW_PERIOD", "0"),
        ("STRATEGY_SLOW_PERIOD", "2.5"),
        ("STRATEGY_ATR_PERIOD", "0"),
        ("STRATEGY_ATR_PERIOD", "-1"),
        ("STRATEGY_ATR_PERIOD", "false"),
        ("STRATEGY_MINIMUM_ATR", "-0.1"),
        ("STRATEGY_MINIMUM_ATR", "nan"),
        ("STRATEGY_MINIMUM_ATR", "inf"),
        ("STOP_ATR_MULTIPLIER", "0"),
        ("STOP_ATR_MULTIPLIER", "-1.5"),
        ("STOP_ATR_MULTIPLIER", "nan"),
        ("STOP_ATR_MULTIPLIER", "inf"),
        ("STOP_ATR_MULTIPLIER", "true"),
    ],
)
def test_invalid_strategy_and_stop_settings_are_rejected(make_settings, env_key, raw):
    with pytest.raises(ValueError):
        make_settings(**{env_key: raw})
