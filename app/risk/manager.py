from __future__ import annotations

import logging
import math
from datetime import datetime, timezone

from app.risk.models import RiskConfig, RiskDecision, RiskState
from app.risk.sizing import calculate_position_size

logger = logging.getLogger(__name__)

from app.database.models import (
    initialize_risk_state_database,
    load_risk_state,
    save_risk_state,
)

class RiskManager:
    def __init__(
        self,
        *,
        initial_equity: float,
        config: RiskConfig | None = None,
    ) -> None:
        if not math.isfinite(initial_equity) or initial_equity <= 0:
            raise ValueError("initial_equity must be greater than zero")

        self.config = config or RiskConfig()
        self._validate_config()

        self.state = RiskState(
            equity_peak=initial_equity,
            day_start_equity=initial_equity,
        )

        initialize_risk_state_database()

    def _validate_config(self) -> None:
        if not 0 < self.config.risk_per_trade <= 1:
            raise ValueError(
                "risk_per_trade must be between 0 and 1"
            )

        if not 0 < self.config.daily_loss_limit_pct <= 1:
            raise ValueError(
                "daily_loss_limit_pct must be between 0 and 1"
            )

        if not 0 < self.config.max_drawdown_pct <= 1:
            raise ValueError(
                "max_drawdown_pct must be between 0 and 1"
            )

        if self.config.max_concurrent_positions < 1:
            raise ValueError(
                "max_concurrent_positions must be at least 1"
            )

        if (
            not math.isfinite(self.config.maximum_position_pct)
            or self.config.maximum_position_pct <= 0
        ):
            raise ValueError(
                "maximum_position_pct must be greater than zero"
            )

        if (
            not math.isfinite(self.config.minimum_position_size)
            or self.config.minimum_position_size < 0
        ):
            raise ValueError(
                "minimum_position_size cannot be negative"
            )
        
    def _update_day(self, timestamp: datetime, equity: float | None = None) -> None:
        """
        Advance the UTC trading day. Time only moves FORWARD.

        A timestamp that falls on an EARLIER UTC day than the current one
        (for example an event replayed from a stale candle) is ignored: it
        can neither move the current day backwards nor reset the daily
        realized PnL / daily-loss bookkeeping.

        When the day rolls forward, the daily baseline is the equity
        carried by the triggering event, or, if the event carries none
        (a realized-PnL record), the last equity observed by
        update_equity().
        """
        timestamp = timestamp.astimezone(timezone.utc)
        day = timestamp.date().isoformat()

        if self.state.current_day is None:
            self.state.current_day = day
            return

        if day < self.state.current_day:
            return

        if day != self.state.current_day:
            self.state.current_day = day

            if equity is not None:
                self.state.day_start_equity = equity
            elif self.state.last_known_equity > 0:
                self.state.day_start_equity = self.state.last_known_equity

            self.state.realized_daily_pnl = 0.0

    def update_equity(
        self,
        *,
        equity: float,
        timestamp: datetime,
    ) -> None:

        if not math.isfinite(equity) or equity <= 0:
            raise ValueError("equity must be greater than zero")

        self._update_day(timestamp, equity)

        self.state.last_known_equity = equity

        self.state.equity_peak = max(
            self.state.equity_peak,
            equity,
        )

        drawdown = (
            self.state.equity_peak - equity
        ) / self.state.equity_peak

        if drawdown >= self.config.max_drawdown_pct:
            self.state.halted = True
            self.state.halt_reason = "drawdown limit exceeded"

        self.save_state()

    def record_realized_pnl(
        self,
        *,
        pnl: float,
        timestamp: datetime,
    ) -> None:

        if not math.isfinite(pnl):
            raise ValueError("pnl must be finite")

        self._update_day(timestamp)

        self.state.realized_daily_pnl += pnl

        if self.state.day_start_equity <= 0:
            raise ValueError("day_start_equity must be greater than zero")

        daily_loss = (
            -self.state.realized_daily_pnl
            / self.state.day_start_equity
        )

        if daily_loss >= self.config.daily_loss_limit_pct:
            self.state.halted = True
            self.state.halt_reason = "daily loss limit exceeded"

        self.save_state()

    def register_position_open(self) -> bool:
        if (
            self.state.concurrent_positions
            >= self.config.max_concurrent_positions
        ):
            return False

        self.state.concurrent_positions += 1
        self.save_state()
        return True

    def restore_open_positions(self, count: int) -> None:
        if count < 0:
            raise ValueError(
                "count must be greater than or equal to zero"
            )

        if count > self.config.max_concurrent_positions:
            raise ValueError(
                "restored open positions exceed "
                "max_concurrent_positions"
            )

        self.state.concurrent_positions = count
        self.save_state()

    def register_position_close(self) -> None:
        if self.state.concurrent_positions > 0:
            self.state.concurrent_positions -= 1
            self.save_state()

    def evaluate_trade(
        self,
        *,
        equity: float,
        entry_price: float,
        stop_price: float,
        timestamp: datetime,
        fee_rate: float = 0.0,
        fee_pct: float | None = None,
        cash_available: float | None = None,
        slippage_bps: float = 0.0,
        side: str = "LONG",
    ) -> RiskDecision:

        self._validate_config()
        self.update_equity(
            equity=equity,
            timestamp=timestamp,
        )

        if self.state.halted:
            return RiskDecision(
                allowed=False,
                quantity=0.0,
                risk_amount=0.0,
                position_notional=0.0,
                reason=self.state.halt_reason
                or "risk manager halted",
            )

        if (
            self.state.concurrent_positions
            >= self.config.max_concurrent_positions
        ):
            return RiskDecision(
                allowed=False,
                quantity=0.0,
                risk_amount=0.0,
                position_notional=0.0,
                reason="maximum concurrent positions reached",
            )

        try:
            quantity, risk_amount, position_notional = (
                calculate_position_size(
                    equity=equity,
                    entry_price=entry_price,
                    stop_price=stop_price,
                    risk_per_trade=self.config.risk_per_trade,
                    maximum_position_pct=self.config.maximum_position_pct,
                    minimum_position_size=self.config.minimum_position_size,
                    fee_rate=fee_rate,
                    fee_pct=fee_pct,
                    cash_available=cash_available,
                    slippage_bps=slippage_bps,
                    side=side,
                )
            )
        except ValueError as exc:
            return RiskDecision(
                allowed=False,
                quantity=0.0,
                risk_amount=0.0,
                position_notional=0.0,
                reason=str(exc),
            )

        if quantity <= 0:
            return RiskDecision(
                allowed=False,
                quantity=0.0,
                risk_amount=risk_amount,
                position_notional=0.0,
                reason="position size below minimum",
            )

        return RiskDecision(
            allowed=True,
            quantity=quantity,
            risk_amount=risk_amount,
            position_notional=position_notional,
            reason="approved",
        )

    def reset_halt(
        self,
        *,
        current_equity: float | None = None,
        reason: str | None = None,
    ) -> None:
        """
        Explicit operator reset of a risk halt. Not called automatically
        anywhere in the application: halts require human authorization.

        When ``current_equity`` (or, failing that, the last known equity)
        is available, the bookkeeping is re-baselined onto it so the halt
        does not immediately re-trigger from stale pre-halt figures: the
        drawdown peak restarts at the baseline and a violating negative
        daily PnL is zeroed with a fresh day baseline. New losses from
        the baseline still halt normally.
        """
        if current_equity is not None:
            if (
                isinstance(current_equity, bool)
                or not isinstance(current_equity, (int, float))
                or not math.isfinite(current_equity)
                or current_equity <= 0
            ):
                raise ValueError(
                    "current_equity must be greater than zero"
                )

        was_halted = self.state.halted
        prior_reason = self.state.halt_reason
        prior_peak = self.state.equity_peak
        prior_daily_pnl = self.state.realized_daily_pnl

        baseline: float | None = None

        if current_equity is not None:
            baseline = float(current_equity)
        elif self.state.last_known_equity > 0:
            baseline = float(self.state.last_known_equity)

        if baseline is not None:
            self.state.last_known_equity = baseline
            self.state.equity_peak = baseline

            if (
                self.state.realized_daily_pnl < 0
                and self.state.day_start_equity > 0
                and -self.state.realized_daily_pnl
                / self.state.day_start_equity
                >= self.config.daily_loss_limit_pct
            ):
                self.state.realized_daily_pnl = 0.0
                self.state.day_start_equity = baseline

        self.state.halted = False
        self.state.halt_reason = None

        logger.warning(
            "Risk halt reset: was_halted=%s prior_reason=%r "
            "operator_reason=%r baseline_equity=%s prior_peak=%s "
            "prior_daily_pnl=%s",
            was_halted,
            prior_reason,
            reason,
            baseline,
            prior_peak,
            prior_daily_pnl,
        )

        self.save_state()

    def _validate_state_invariants(self, state: RiskState) -> None:
        """
        Fail closed on any internally inconsistent RiskState (corrupt
        persistence, bad rollback snapshot). Numeric fields must be real
        finite numbers (never bool); booleans/counters must have exact
        types; the halted/halt_reason pair must be self-consistent.
        """
        numeric_fields = (
            "equity_peak",
            "day_start_equity",
            "realized_daily_pnl",
            "last_known_equity",
        )

        values = {
            "equity_peak": state.equity_peak,
            "day_start_equity": state.day_start_equity,
            "realized_daily_pnl": state.realized_daily_pnl,
            "last_known_equity": state.last_known_equity,
        }

        for field_name, value in values.items():
            if isinstance(value, bool) or not isinstance(
                value, (int, float)
            ):
                raise ValueError(
                    f"risk state {field_name} must be numeric"
                )

            if not math.isfinite(value):
                raise ValueError(
                    f"risk state {field_name} must be finite"
                )

        if state.equity_peak <= 0:
            raise ValueError("risk state equity_peak must be greater than zero")

        if state.day_start_equity <= 0:
            raise ValueError(
                "risk state day_start_equity must be greater than zero"
            )

        if state.last_known_equity < 0:
            raise ValueError(
                "risk state last_known_equity cannot be negative"
            )

        if isinstance(state.concurrent_positions, bool) or not isinstance(
            state.concurrent_positions, int
        ):
            raise ValueError(
                "risk state concurrent_positions must be an integer"
            )

        if not (
            0
            <= state.concurrent_positions
            <= self.config.max_concurrent_positions
        ):
            raise ValueError(
                "risk state concurrent_positions out of bounds"
            )

        if not isinstance(state.halted, bool):
            raise ValueError("risk state halted must be a boolean")

        if state.halted:
            if not isinstance(state.halt_reason, str) or not state.halt_reason.strip():
                raise ValueError(
                    "halted risk state requires a non-empty halt_reason"
                )
        else:
            if state.halt_reason is not None:
                raise ValueError(
                    "non-halted risk state must have no halt_reason"
                )

    def restore_state(self, state: RiskState) -> None:
        candidate = RiskState(
            equity_peak=state.equity_peak,
            day_start_equity=state.day_start_equity,
            realized_daily_pnl=state.realized_daily_pnl,
            concurrent_positions=state.concurrent_positions,
            current_day=state.current_day,
            halted=state.halted,
            halt_reason=state.halt_reason,
            last_known_equity=state.last_known_equity,
        )

        self._validate_state_invariants(candidate)

        self.state = candidate

        self.save_state()

    def save_state(self) -> None:
        save_risk_state(
            equity_peak=self.state.equity_peak,
            day_start_equity=self.state.day_start_equity,
            realized_daily_pnl=self.state.realized_daily_pnl,
            concurrent_positions=self.state.concurrent_positions,
            current_day=self.state.current_day,
            halted=self.state.halted,
            halt_reason=self.state.halt_reason,
            last_known_equity=self.state.last_known_equity,
        )

    def load_state(self) -> bool:
        state = load_risk_state()

        if state is None:
            return False

        numeric_fields = (
            "equity_peak",
            "day_start_equity",
            "realized_daily_pnl",
            "last_known_equity",
        )

        for field_name in numeric_fields:
            value = state[field_name]

            if value is None:
                continue

            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(
                    f"persisted risk {field_name} must be numeric"
                )

            if not math.isfinite(value):
                raise ValueError(
                    f"persisted risk {field_name} must be finite"
                )

        if not isinstance(state["halted"], bool):
            raise ValueError(
                "persisted risk halted flag must be 0 or 1"
            )

        halt_reason = state["halt_reason"]

        if halt_reason is not None and not isinstance(halt_reason, str):
            raise ValueError(
                "persisted risk halt_reason must be a string or None"
            )

        if isinstance(state["concurrent_positions"], bool) or not isinstance(
            state["concurrent_positions"], int
        ):
            raise ValueError(
                "persisted risk concurrent_positions must be an integer"
            )

        candidate = RiskState(
            equity_peak=state["equity_peak"],
            day_start_equity=state["day_start_equity"],
            realized_daily_pnl=state["realized_daily_pnl"],
            concurrent_positions=state["concurrent_positions"],
            current_day=state["current_day"],
            halted=state["halted"],
            halt_reason=state["halt_reason"],
            last_known_equity=(
                state["last_known_equity"]
                if state.get("last_known_equity") is not None
                else state["day_start_equity"]
            ),
        )

        self._validate_state_invariants(candidate)

        self.state = candidate

        return True