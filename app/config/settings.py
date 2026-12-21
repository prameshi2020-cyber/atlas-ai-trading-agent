"""Runtime configuration for ATLAS.

Two backends share one parsing contract (the ``parse_*`` helpers below):

- pydantic-settings when it is installed: reads the environment and ``.env``.
- a dependency-free fallback used *only* when pydantic-settings cannot be
  imported: reads the environment only; ``.env`` is not consulted.

Invalid configuration always fails fast with ValueError. It is never silently
replaced by a default: a trading system must not start on a configuration it
did not understand. Contract: tests/test_settings_contract.py.
"""
from __future__ import annotations

import math
import os
import re
from typing import Annotated, Any

DEFAULT_ENVIRONMENT = "development"
DEFAULT_DEBUG = True
DEFAULT_MARKET_POLL_INTERVAL_SECONDS = 60
DEFAULT_TIMEFRAME = "1m"
SUPPORTED_TIMEFRAMES = ("1m", "5m", "15m", "30m", "1h", "4h", "1d")
DEFAULT_SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
DEFAULT_CLAUDE_MODEL = "claude-fable-5-1"
# Deferred (strict next-candle) execution is opt-in. It must stay False until
# production activation is explicitly authorised.
DEFAULT_DEFER_EXECUTION = False
DEFAULT_BINANCE_BASE_URL = "https://api.binance.us"
DEFAULT_MARKET_DATA_PROVIDER = "binance"
DEFAULT_GATEIO_BASE_URL = "https://api.gateio.ws"
SUPPORTED_MARKET_DATA_PROVIDERS = ("binance", "gateio")
DEFAULT_RISK_PER_TRADE = 0.01
DEFAULT_MAXIMUM_POSITION_PCT = 1.0
DEFAULT_DAILY_LOSS_LIMIT_PCT = 0.03
DEFAULT_MAX_DRAWDOWN_PCT = 0.10
DEFAULT_MAX_CONCURRENT_POSITIONS = 1
DEFAULT_MINIMUM_POSITION_SIZE = 0.0
DEFAULT_PAPER_FEE_RATE = 0.001
DEFAULT_PAPER_SLIPPAGE_BPS = 0.0
DEFAULT_STRATEGY_FAST_PERIOD = 3
DEFAULT_STRATEGY_SLOW_PERIOD = 5
DEFAULT_STRATEGY_ATR_PERIOD = 3
DEFAULT_STRATEGY_MINIMUM_ATR = 0.0
DEFAULT_STOP_ATR_MULTIPLIER = 1.5
DEFAULT_REVERSAL_COOLDOWN_SECONDS = 0.0
DEFAULT_REVERSAL_MIN_MOVE_BPS = 0.0
DEFAULT_BREAKEVEN_TRIGGER_R = 0.0
DEFAULT_BREAKEVEN_BUFFER_BPS = 0.0

_SYMBOL_PATTERN = re.compile(r"^[A-Z0-9]+$")
_INTEGER_PATTERN = re.compile(r"^[+-]?\d+$")
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


# --- shared parsing contract -----------------------------------------------------


def parse_symbols(value: Any) -> list[str]:
    """Comma-separated symbols -> trimmed, upper-cased, de-duplicated list (order kept)."""
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, (list, tuple)):
        items = [str(item) for item in value]
    else:
        raise ValueError(f"symbols must be a comma-separated string, got {type(value).__name__}")

    symbols: list[str] = []
    for raw in items:
        symbol = raw.strip().upper()
        if not symbol:
            continue
        if not _SYMBOL_PATTERN.match(symbol):
            raise ValueError(f"invalid symbol {raw.strip()!r}; expected letters and digits only, e.g. BTCUSDT")
        if symbol not in symbols:
            symbols.append(symbol)
    if not symbols:
        raise ValueError("symbols cannot be empty")
    return symbols


def parse_debug(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise ValueError(f"debug must be one of {sorted(_TRUE | _FALSE)}, got {value!r}")


def parse_defer_execution(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise ValueError(f"defer_execution must be one of {sorted(_TRUE | _FALSE)}, got {value!r}")


def parse_poll_interval(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError(f"market_poll_interval_seconds must be an integer > 0, got {value!r}")
    if isinstance(value, int):
        seconds = value
    else:
        text = str(value).strip()
        if not _INTEGER_PATTERN.match(text):
            raise ValueError(f"market_poll_interval_seconds must be an integer > 0, got {value!r}")
        seconds = int(text)
    if seconds <= 0:
        raise ValueError(f"market_poll_interval_seconds must be an integer > 0, got {value!r}")
    return seconds


def parse_claude_model(value: Any) -> str:
    model = str(value).strip()
    if not model:
        raise ValueError("claude_model cannot be empty")
    return model


def parse_environment(value: Any) -> str:
    environment = str(value).strip()
    if not environment:
        raise ValueError("environment cannot be empty")
    return environment


def parse_binance_base_url(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError(f"binance_base_url must be a string, got {type(value).__name__}")
    url = value.strip().rstrip("/")
    if not url:
        raise ValueError("binance_base_url cannot be empty")
    if not (url.startswith("https://") or url.startswith("http://")):
        raise ValueError(f"binance_base_url must start with 'https://' or 'http://', got {value!r}")
    remainder = url.split("://", 1)[1]
    if not remainder or any(ch.isspace() for ch in url):
        raise ValueError(f"binance_base_url must be a valid base URL without whitespace, got {value!r}")
    return url


def parse_market_data_provider(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError(f"market_data_provider must be a string, got {type(value).__name__}")
    provider = value.strip().lower()
    if provider not in SUPPORTED_MARKET_DATA_PROVIDERS:
        raise ValueError(
            f"Unsupported market_data_provider {value!r}; expected one of {SUPPORTED_MARKET_DATA_PROVIDERS}"
        )
    return provider


def parse_timeframe(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError(f"timeframe must be a string, got {type(value).__name__}")
    timeframe = value.strip().lower()
    if timeframe not in SUPPORTED_TIMEFRAMES:
        raise ValueError(
            f"Unsupported timeframe {value!r}; expected one of {SUPPORTED_TIMEFRAMES}"
        )
    return timeframe


def parse_gateio_base_url(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError(f"gateio_base_url must be a string, got {type(value).__name__}")
    url = value.strip().rstrip("/")
    if not url:
        raise ValueError("gateio_base_url cannot be empty")
    if not (url.startswith("https://") or url.startswith("http://")):
        raise ValueError(f"gateio_base_url must start with 'https://' or 'http://', got {value!r}")
    remainder = url.split("://", 1)[1]
    if not remainder or any(ch.isspace() for ch in url):
        raise ValueError(f"gateio_base_url must be a valid base URL without whitespace, got {value!r}")
    return url


def _parse_finite_float(name: str, value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{name} must be a finite number, got {value!r}")
        try:
            number = float(text)
        except ValueError as exc:
            raise ValueError(f"{name} must be a finite number, got {value!r}") from exc
    else:
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return number


def _parse_positive_ratio(name: str, value: Any) -> float:
    number = _parse_finite_float(name, value)
    if number <= 0.0 or number > 1.0:
        raise ValueError(f"{name} must be in (0, 1], got {value!r}")
    return number


def _parse_non_negative_float(name: str, value: Any) -> float:
    number = _parse_finite_float(name, value)
    if number < 0.0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return number


def parse_risk_per_trade(value: Any) -> float:
    return _parse_positive_ratio("risk_per_trade", value)


def parse_maximum_position_pct(value: Any) -> float:
    return _parse_positive_ratio("maximum_position_pct", value)


def parse_daily_loss_limit_pct(value: Any) -> float:
    return _parse_positive_ratio("daily_loss_limit_pct", value)


def parse_max_drawdown_pct(value: Any) -> float:
    return _parse_positive_ratio("max_drawdown_pct", value)


def parse_max_concurrent_positions(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError(f"max_concurrent_positions must be an integer >= 1, got {value!r}")
    if isinstance(value, int):
        count = value
    else:
        text = str(value).strip()
        if not _INTEGER_PATTERN.match(text):
            raise ValueError(f"max_concurrent_positions must be an integer >= 1, got {value!r}")
        count = int(text)
    if count < 1:
        raise ValueError(f"max_concurrent_positions must be an integer >= 1, got {value!r}")
    return count


def parse_minimum_position_size(value: Any) -> float:
    return _parse_non_negative_float("minimum_position_size", value)


def parse_paper_fee_rate(value: Any) -> float:
    return _parse_non_negative_float("paper_fee_rate", value)


def parse_paper_slippage_bps(value: Any) -> float:
    parsed = _parse_non_negative_float("paper_slippage_bps", value)
    if parsed >= 10_000.0:
        raise ValueError(
            f"paper_slippage_bps must be less than 10000, got {value!r}"
        )
    return parsed


def _parse_positive_int(name: str, value: Any, *, minimum: int = 1) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer >= {minimum}, got {value!r}")
    if isinstance(value, int):
        number = value
    else:
        text = str(value).strip()
        if not _INTEGER_PATTERN.match(text):
            raise ValueError(f"{name} must be an integer >= {minimum}, got {value!r}")
        number = int(text)
    if number < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}, got {value!r}")
    return number


def parse_strategy_fast_period(value: Any) -> int:
    return _parse_positive_int("strategy_fast_period", value, minimum=1)


def parse_strategy_slow_period(value: Any) -> int:
    return _parse_positive_int("strategy_slow_period", value, minimum=2)


def parse_strategy_atr_period(value: Any) -> int:
    return _parse_positive_int("strategy_atr_period", value, minimum=1)


def parse_strategy_minimum_atr(value: Any) -> float:
    return _parse_non_negative_float("strategy_minimum_atr", value)


def parse_stop_atr_multiplier(value: Any) -> float:
    number = _parse_finite_float("stop_atr_multiplier", value)
    if number <= 0.0:
        raise ValueError(f"stop_atr_multiplier must be > 0, got {value!r}")
    return number


def parse_reversal_cooldown_seconds(value: Any) -> float:
    number = _parse_finite_float("reversal_cooldown_seconds", value)
    if number < 0.0:
        raise ValueError(f"reversal_cooldown_seconds must be >= 0, got {value!r}")
    return number


def parse_reversal_min_move_bps(value: Any) -> float:
    number = _parse_finite_float("reversal_min_move_bps", value)
    if number < 0.0:
        raise ValueError(f"reversal_min_move_bps must be >= 0, got {value!r}")
    return number


def parse_breakeven_trigger_r(value: Any) -> float:
    number = _parse_finite_float("breakeven_trigger_r", value)
    if number < 0.0:
        raise ValueError(f"breakeven_trigger_r must be >= 0, got {value!r}")
    return number


def parse_breakeven_buffer_bps(value: Any) -> float:
    number = _parse_finite_float("breakeven_buffer_bps", value)
    if number < 0.0:
        raise ValueError(f"breakeven_buffer_bps must be >= 0, got {value!r}")
    return number


def _validate_strategy_periods(fast_period: int, slow_period: int) -> None:
    if fast_period >= slow_period:
        raise ValueError(
            f"strategy_fast_period ({fast_period}) must be smaller than strategy_slow_period ({slow_period})"
        )


# --- backends ------------------------------------------------------------------------

try:
    from pydantic import field_validator, model_validator
    from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
except ImportError:
    SETTINGS_BACKEND = "fallback"

    class Settings:
        """Environment-only settings used when pydantic-settings is not installed."""

        def __init__(self, **_: Any) -> None:
            self.environment = parse_environment(os.getenv("ENVIRONMENT", DEFAULT_ENVIRONMENT))
            self.debug = parse_debug(os.getenv("DEBUG", DEFAULT_DEBUG))
            self.market_poll_interval_seconds = parse_poll_interval(
                os.getenv("MARKET_POLL_INTERVAL_SECONDS", DEFAULT_MARKET_POLL_INTERVAL_SECONDS)
            )
            self.symbols = parse_symbols(os.getenv("SYMBOLS", list(DEFAULT_SYMBOLS)))
            self.timeframe = parse_timeframe(os.getenv("TIMEFRAME", DEFAULT_TIMEFRAME))
            self.claude_model = parse_claude_model(os.getenv("CLAUDE_MODEL", DEFAULT_CLAUDE_MODEL))
            self.defer_execution = parse_defer_execution(os.getenv("DEFER_EXECUTION", DEFAULT_DEFER_EXECUTION))
            self.binance_base_url = parse_binance_base_url(
                os.getenv("BINANCE_BASE_URL", DEFAULT_BINANCE_BASE_URL)
            )
            self.market_data_provider = parse_market_data_provider(
                os.getenv("MARKET_DATA_PROVIDER", DEFAULT_MARKET_DATA_PROVIDER)
            )
            self.gateio_base_url = parse_gateio_base_url(
                os.getenv("GATEIO_BASE_URL", DEFAULT_GATEIO_BASE_URL)
            )
            self.risk_per_trade = parse_risk_per_trade(
                os.getenv("RISK_PER_TRADE", DEFAULT_RISK_PER_TRADE)
            )
            self.maximum_position_pct = parse_maximum_position_pct(
                os.getenv("MAXIMUM_POSITION_PCT", DEFAULT_MAXIMUM_POSITION_PCT)
            )
            self.daily_loss_limit_pct = parse_daily_loss_limit_pct(
                os.getenv("DAILY_LOSS_LIMIT_PCT", DEFAULT_DAILY_LOSS_LIMIT_PCT)
            )
            self.max_drawdown_pct = parse_max_drawdown_pct(
                os.getenv("MAX_DRAWDOWN_PCT", DEFAULT_MAX_DRAWDOWN_PCT)
            )
            self.max_concurrent_positions = parse_max_concurrent_positions(
                os.getenv("MAX_CONCURRENT_POSITIONS", DEFAULT_MAX_CONCURRENT_POSITIONS)
            )
            self.minimum_position_size = parse_minimum_position_size(
                os.getenv("MINIMUM_POSITION_SIZE", DEFAULT_MINIMUM_POSITION_SIZE)
            )
            self.paper_fee_rate = parse_paper_fee_rate(
                os.getenv("PAPER_FEE_RATE", DEFAULT_PAPER_FEE_RATE)
            )
            self.paper_slippage_bps = parse_paper_slippage_bps(
                os.getenv("PAPER_SLIPPAGE_BPS", DEFAULT_PAPER_SLIPPAGE_BPS)
            )
            self.strategy_fast_period = parse_strategy_fast_period(
                os.getenv("STRATEGY_FAST_PERIOD", DEFAULT_STRATEGY_FAST_PERIOD)
            )
            self.strategy_slow_period = parse_strategy_slow_period(
                os.getenv("STRATEGY_SLOW_PERIOD", DEFAULT_STRATEGY_SLOW_PERIOD)
            )
            _validate_strategy_periods(
                self.strategy_fast_period,
                self.strategy_slow_period,
            )
            self.strategy_atr_period = parse_strategy_atr_period(
                os.getenv("STRATEGY_ATR_PERIOD", DEFAULT_STRATEGY_ATR_PERIOD)
            )
            self.strategy_minimum_atr = parse_strategy_minimum_atr(
                os.getenv("STRATEGY_MINIMUM_ATR", DEFAULT_STRATEGY_MINIMUM_ATR)
            )
            self.stop_atr_multiplier = parse_stop_atr_multiplier(
                os.getenv("STOP_ATR_MULTIPLIER", DEFAULT_STOP_ATR_MULTIPLIER)
            )
            self.reversal_cooldown_seconds = parse_reversal_cooldown_seconds(
                os.getenv("REVERSAL_COOLDOWN_SECONDS", DEFAULT_REVERSAL_COOLDOWN_SECONDS)
            )
            self.reversal_min_move_bps = parse_reversal_min_move_bps(
                os.getenv("REVERSAL_MIN_MOVE_BPS", DEFAULT_REVERSAL_MIN_MOVE_BPS)
            )
            self.breakeven_trigger_r = parse_breakeven_trigger_r(
                os.getenv("BREAKEVEN_TRIGGER_R", DEFAULT_BREAKEVEN_TRIGGER_R)
            )
            self.breakeven_buffer_bps = parse_breakeven_buffer_bps(
                os.getenv("BREAKEVEN_BUFFER_BPS", DEFAULT_BREAKEVEN_BUFFER_BPS)
            )

else:
    SETTINGS_BACKEND = "pydantic-settings"

    class Settings(BaseSettings):
        environment: str = DEFAULT_ENVIRONMENT
        debug: bool = DEFAULT_DEBUG
        market_poll_interval_seconds: int = DEFAULT_MARKET_POLL_INTERVAL_SECONDS
        # NoDecode: pydantic-settings must not JSON-decode SYMBOLS; the shared CSV parser owns it.
        symbols: Annotated[list[str], NoDecode] = list(DEFAULT_SYMBOLS)
        timeframe: str = DEFAULT_TIMEFRAME
        claude_model: str = DEFAULT_CLAUDE_MODEL
        defer_execution: bool = DEFAULT_DEFER_EXECUTION
        binance_base_url: str = DEFAULT_BINANCE_BASE_URL
        market_data_provider: str = DEFAULT_MARKET_DATA_PROVIDER
        gateio_base_url: str = DEFAULT_GATEIO_BASE_URL
        risk_per_trade: float = DEFAULT_RISK_PER_TRADE
        maximum_position_pct: float = DEFAULT_MAXIMUM_POSITION_PCT
        daily_loss_limit_pct: float = DEFAULT_DAILY_LOSS_LIMIT_PCT
        max_drawdown_pct: float = DEFAULT_MAX_DRAWDOWN_PCT
        max_concurrent_positions: int = DEFAULT_MAX_CONCURRENT_POSITIONS
        minimum_position_size: float = DEFAULT_MINIMUM_POSITION_SIZE
        paper_fee_rate: float = DEFAULT_PAPER_FEE_RATE
        paper_slippage_bps: float = DEFAULT_PAPER_SLIPPAGE_BPS
        strategy_fast_period: int = DEFAULT_STRATEGY_FAST_PERIOD
        strategy_slow_period: int = DEFAULT_STRATEGY_SLOW_PERIOD
        strategy_atr_period: int = DEFAULT_STRATEGY_ATR_PERIOD
        strategy_minimum_atr: float = DEFAULT_STRATEGY_MINIMUM_ATR
        stop_atr_multiplier: float = DEFAULT_STOP_ATR_MULTIPLIER
        reversal_cooldown_seconds: float = DEFAULT_REVERSAL_COOLDOWN_SECONDS
        reversal_min_move_bps: float = DEFAULT_REVERSAL_MIN_MOVE_BPS
        breakeven_trigger_r: float = DEFAULT_BREAKEVEN_TRIGGER_R
        breakeven_buffer_bps: float = DEFAULT_BREAKEVEN_BUFFER_BPS

        model_config = SettingsConfigDict(
            env_file=".env",
            env_file_encoding="utf-8",
            extra="ignore",
        )

        @field_validator("environment", mode="before")
        @classmethod
        def _validate_environment(cls, value: Any) -> str:
            return parse_environment(value)

        @field_validator("debug", mode="before")
        @classmethod
        def _validate_debug(cls, value: Any) -> bool:
            return parse_debug(value)

        @field_validator("market_poll_interval_seconds", mode="before")
        @classmethod
        def _validate_poll_interval(cls, value: Any) -> int:
            return parse_poll_interval(value)

        @field_validator("symbols", mode="before")
        @classmethod
        def _validate_symbols(cls, value: Any) -> list[str]:
            return parse_symbols(value)

        @field_validator("timeframe", mode="before")
        @classmethod
        def _validate_timeframe(cls, value: Any) -> str:
            return parse_timeframe(value)

        @field_validator("claude_model", mode="before")
        @classmethod
        def _validate_claude_model(cls, value: Any) -> str:
            return parse_claude_model(value)

        @field_validator("defer_execution", mode="before")
        @classmethod
        def _validate_defer_execution(cls, value: Any) -> bool:
            return parse_defer_execution(value)

        @field_validator("binance_base_url", mode="before")
        @classmethod
        def _validate_binance_base_url(cls, value: Any) -> str:
            return parse_binance_base_url(value)

        @field_validator("market_data_provider", mode="before")
        @classmethod
        def _validate_market_data_provider(cls, value: Any) -> str:
            return parse_market_data_provider(value)

        @field_validator("gateio_base_url", mode="before")
        @classmethod
        def _validate_gateio_base_url(cls, value: Any) -> str:
            return parse_gateio_base_url(value)

        @field_validator("risk_per_trade", mode="before")
        @classmethod
        def _validate_risk_per_trade(cls, value: Any) -> float:
            return parse_risk_per_trade(value)

        @field_validator("maximum_position_pct", mode="before")
        @classmethod
        def _validate_maximum_position_pct(cls, value: Any) -> float:
            return parse_maximum_position_pct(value)

        @field_validator("daily_loss_limit_pct", mode="before")
        @classmethod
        def _validate_daily_loss_limit_pct(cls, value: Any) -> float:
            return parse_daily_loss_limit_pct(value)

        @field_validator("max_drawdown_pct", mode="before")
        @classmethod
        def _validate_max_drawdown_pct(cls, value: Any) -> float:
            return parse_max_drawdown_pct(value)

        @field_validator("max_concurrent_positions", mode="before")
        @classmethod
        def _validate_max_concurrent_positions(cls, value: Any) -> int:
            return parse_max_concurrent_positions(value)

        @field_validator("minimum_position_size", mode="before")
        @classmethod
        def _validate_minimum_position_size(cls, value: Any) -> float:
            return parse_minimum_position_size(value)

        @field_validator("paper_fee_rate", mode="before")
        @classmethod
        def _validate_paper_fee_rate(cls, value: Any) -> float:
            return parse_paper_fee_rate(value)

        @field_validator("paper_slippage_bps", mode="before")
        @classmethod
        def _validate_paper_slippage_bps(cls, value: Any) -> float:
            return parse_paper_slippage_bps(value)

        @field_validator("strategy_fast_period", mode="before")
        @classmethod
        def _validate_strategy_fast_period(cls, value: Any) -> int:
            return parse_strategy_fast_period(value)

        @field_validator("strategy_slow_period", mode="before")
        @classmethod
        def _validate_strategy_slow_period(cls, value: Any) -> int:
            return parse_strategy_slow_period(value)

        @field_validator("strategy_atr_period", mode="before")
        @classmethod
        def _validate_strategy_atr_period(cls, value: Any) -> int:
            return parse_strategy_atr_period(value)

        @field_validator("strategy_minimum_atr", mode="before")
        @classmethod
        def _validate_strategy_minimum_atr(cls, value: Any) -> float:
            return parse_strategy_minimum_atr(value)

        @field_validator("stop_atr_multiplier", mode="before")
        @classmethod
        def _validate_stop_atr_multiplier(cls, value: Any) -> float:
            return parse_stop_atr_multiplier(value)

        @field_validator("reversal_cooldown_seconds", mode="before")
        @classmethod
        def _validate_reversal_cooldown_seconds(cls, value: Any) -> float:
            return parse_reversal_cooldown_seconds(value)

        @field_validator("reversal_min_move_bps", mode="before")
        @classmethod
        def _validate_reversal_min_move_bps(cls, value: Any) -> float:
            return parse_reversal_min_move_bps(value)

        @field_validator("breakeven_trigger_r", mode="before")
        @classmethod
        def _validate_breakeven_trigger_r(cls, value: Any) -> float:
            return parse_breakeven_trigger_r(value)

        @field_validator("breakeven_buffer_bps", mode="before")
        @classmethod
        def _validate_breakeven_buffer_bps(cls, value: Any) -> float:
            return parse_breakeven_buffer_bps(value)

        @model_validator(mode="after")
        def _validate_strategy_period_order(self) -> "Settings":
            _validate_strategy_periods(
                self.strategy_fast_period,
                self.strategy_slow_period,
            )
            return self


settings = Settings()