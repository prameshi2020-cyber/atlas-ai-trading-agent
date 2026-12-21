from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

from app.database.models import DuplicateIntentError
from app.strategy.stop_policy import StopPolicy
from app.market.models import Candle
from app.trading.execution import ExecutionEngine, TradeExecution
from app.trading import intent_manager
from app.trading.intent_eligibility import (
    EXECUTE,
    EXPIRE,
    evaluate_intent_eligibility,
    timeframe_to_timedelta,
)
from datetime import timezone


@dataclass(slots=True)
class RunnerResult:
    action: str
    execution: TradeExecution | None
    reason: str


class PaperTradingRunner:
    """
    Coordinates strategy decisions with the ExecutionEngine
    and persists completed trades in the trade journal.
    """

    def __init__(
        self,
        *,
        execution_engine: ExecutionEngine,
        stop_policy: StopPolicy,
        defer_execution: bool = False,
        reversal_cooldown_seconds: float = 0.0,
        reversal_min_move_bps: float = 0.0,
        breakeven_trigger_r: float = 0.0,
        breakeven_buffer_bps: float = 0.0,
    ) -> None:
        if (
            not isinstance(reversal_cooldown_seconds, (int, float))
            or isinstance(reversal_cooldown_seconds, bool)
            or not math.isfinite(reversal_cooldown_seconds)
            or reversal_cooldown_seconds < 0.0
        ):
            raise ValueError("reversal_cooldown_seconds must be a finite non-negative number")
        if (
            not isinstance(reversal_min_move_bps, (int, float))
            or isinstance(reversal_min_move_bps, bool)
            or not math.isfinite(reversal_min_move_bps)
            or reversal_min_move_bps < 0.0
        ):
            raise ValueError("reversal_min_move_bps must be a finite non-negative number")

        self.execution_engine = execution_engine
        self.stop_policy = stop_policy
        self.defer_execution = defer_execution
        if (
            not isinstance(breakeven_trigger_r, (int, float))
            or isinstance(breakeven_trigger_r, bool)
            or not math.isfinite(breakeven_trigger_r)
            or breakeven_trigger_r < 0.0
        ):
            raise ValueError("breakeven_trigger_r must be a finite non-negative number")
        if (
            not isinstance(breakeven_buffer_bps, (int, float))
            or isinstance(breakeven_buffer_bps, bool)
            or not math.isfinite(breakeven_buffer_bps)
            or breakeven_buffer_bps < 0.0
        ):
            raise ValueError("breakeven_buffer_bps must be a finite non-negative number")

        self.reversal_cooldown_seconds = float(reversal_cooldown_seconds)
        self.reversal_min_move_bps = float(reversal_min_move_bps)
        self.breakeven_trigger_r = float(breakeven_trigger_r)
        self.breakeven_buffer_bps = float(breakeven_buffer_bps)

    def _maybe_apply_breakeven_stop(
        self,
        *,
        position,
        latest_close: float,
    ) -> bool:
        if self.breakeven_trigger_r == 0.0:
            return False

        entry_price = getattr(position, "entry_price", None)
        stop_price = getattr(position, "stop_price", None)
        side = getattr(position, "side", None)

        if (
            side not in {"LONG", "SHORT"}
            or not isinstance(entry_price, (int, float))
            or not isinstance(stop_price, (int, float))
            or not isinstance(latest_close, (int, float))
            or not math.isfinite(entry_price)
            or not math.isfinite(stop_price)
            or not math.isfinite(latest_close)
            or entry_price <= 0.0
            or stop_price <= 0.0
            or latest_close <= 0.0
        ):
            return False

        entry = float(entry_price)
        stop = float(stop_price)
        close = float(latest_close)

        # Already at or beyond breakeven -> never recompute risk or widen stop.
        if side == "LONG" and stop >= entry:
            return False
        if side == "SHORT" and stop <= entry:
            return False

        initial_risk = abs(entry - stop)
        if initial_risk <= 0.0:
            return False

        if side == "LONG":
            trigger_price = entry + (self.breakeven_trigger_r * initial_risk)
            if close < trigger_price:
                return False
            target_stop = entry * (1.0 + self.breakeven_buffer_bps / 10_000.0)
            if target_stop <= stop or target_stop >= close:
                return False
        else:
            trigger_price = entry - (self.breakeven_trigger_r * initial_risk)
            if close > trigger_price:
                return False
            target_stop = entry * (1.0 - self.breakeven_buffer_bps / 10_000.0)
            if target_stop >= stop or target_stop <= close:
                return False

        pm = self.execution_engine.position_manager
        if hasattr(pm, "update_stop_price"):
            pm.update_stop_price(position.symbol, target_stop)
        else:
            position.stop_price = target_stop
        return True

    def _check_reversal_gate(
        self,
        *,
        position,
        entry_price: float,
        timestamp,
    ) -> RunnerResult | None:
        if self.reversal_cooldown_seconds == 0.0 and self.reversal_min_move_bps == 0.0:
            return None

        if self.reversal_cooldown_seconds > 0.0:
            entry_time = getattr(position, "entry_time", None)
            if not isinstance(entry_time, datetime) or not isinstance(timestamp, datetime):
                return RunnerResult(
                    action="HOLD",
                    execution=None,
                    reason="reversal blocked: invalid timestamp",
                )
            try:
                elapsed_seconds = (timestamp - entry_time).total_seconds()
            except TypeError:
                return RunnerResult(
                    action="HOLD",
                    execution=None,
                    reason="reversal blocked: timezone mismatch",
                )
            if elapsed_seconds < self.reversal_cooldown_seconds:
                return RunnerResult(
                    action="HOLD",
                    execution=None,
                    reason="reversal blocked by cooldown",
                )

        if self.reversal_min_move_bps > 0.0:
            pos_entry = getattr(position, "entry_price", None)
            if (
                not isinstance(pos_entry, (int, float))
                or not math.isfinite(pos_entry)
                or pos_entry <= 0.0
                or not math.isfinite(entry_price)
                or entry_price <= 0.0
            ):
                return RunnerResult(
                    action="HOLD",
                    execution=None,
                    reason="reversal blocked: invalid price",
                )
            move_bps = abs(entry_price - float(pos_entry)) / float(pos_entry) * 10_000.0
            if move_bps < self.reversal_min_move_bps:
                return RunnerResult(
                    action="HOLD",
                    execution=None,
                    reason="reversal blocked by min move",
                )

        return None

    def open(
        self,
        *,
        symbol: str,
        side: str,
        entry_price: float,
        stop_price: float,
        timestamp: datetime,
    ) -> RunnerResult:

        if self.execution_engine.position_manager.has_position(symbol):
            return RunnerResult(
                action="OPEN",
                execution=None,
                reason="position already exists",
            )

        if isinstance(timestamp, datetime):
            if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            else:
                timestamp = timestamp.astimezone(timezone.utc)

        execution = self.execution_engine.open_position(
            symbol=symbol,
            side=side,
            entry_price=entry_price,
            stop_price=stop_price,
            timestamp=timestamp,
        )

        return RunnerResult(
            action="OPEN",
            execution=execution,
            reason=execution.result.reason,
        )

    def close(
        self,
        *,
        symbol: str,
        exit_price: float,
        timestamp: datetime,
        exit_reason: str = "manual",
        order_id: str | None = None,
    ) -> RunnerResult:

        position = self.execution_engine.position_manager.get_position(
            symbol
        )

        if position is None:
            return RunnerResult(
                action="CLOSE",
                execution=None,
                reason="no open position",
            )

        order_kwargs = {} if order_id is None else {"order_id": order_id}

        execution = self.execution_engine.close_position(
            symbol=symbol,
            exit_price=exit_price,
            timestamp=timestamp,
            exit_reason=exit_reason,
            **order_kwargs,
        )

        if not execution.result.success:
            return RunnerResult(
                action="CLOSE",
                execution=execution,
                reason=execution.result.reason,
            )

        if execution.pnl is None:
            raise RuntimeError(
                "successful close execution must have PnL"
            )

        return RunnerResult(
            action="CLOSE",
            execution=execution,
            reason=exit_reason,
        )

    def process_candles(
        self,
        *,
        symbol: str,
        candles: list[dict] | list[Candle],
        strategy,
        timestamp: datetime,
    ) -> RunnerResult:
        """
        Process the latest closed candle through the strategy.

        Strategy output is expected to be:
            LONG
            SHORT
            FLAT
        """

        if not candles:
            return RunnerResult(
                action="REJECT",
                execution=None,
                reason="candles cannot be empty",
            )

        # DEBUG: show defer flag when processing candles
        # (temporary during Step 3 development)
        # print("DEBUG Runner.defer_execution:", self.defer_execution)

        candle_objects = [
            Candle(
                symbol=symbol,
                timeframe=candle.get("timeframe", "unknown"),
                open=candle["open"],
                high=candle["high"],
                low=candle["low"],
                close=candle["close"],
                volume=candle.get("volume", 0.0),
                timestamp=candle.get("timestamp", timestamp),
            )
            if isinstance(candle, dict)
            else candle
            for candle in candles
        ]

        if self.defer_execution:
            return self._process_candles_deferred(
                symbol=symbol,
                candle_objects=candle_objects,
                strategy=strategy,
                timestamp=timestamp,
            )

        latest_candle = candle_objects[-1]

        try:
            latest_high = float(latest_candle.high)
            latest_low = float(latest_candle.low)
        except (AttributeError, TypeError, ValueError):
            return RunnerResult(
                action="REJECT",
                execution=None,
                reason="invalid latest candle range",
            )

        existing_position = (
            self.execution_engine.position_manager.get_position(symbol)
        )

        if existing_position is not None:
            if existing_position.stop_price is None:
                return RunnerResult(
                    action="REJECT",
                    execution=None,
                    reason="existing position is missing stop price",
                )

            if self.stop_policy.is_triggered(
                side=existing_position.side,
                stop_price=existing_position.stop_price,
                high=latest_high,
                low=latest_low,
            ):
                if existing_position.side == "LONG":
                    if latest_candle.open <= existing_position.stop_price:
                        stop_exit_price = float(latest_candle.open)
                    else:
                        stop_exit_price = existing_position.stop_price
                else:
                    if latest_candle.open >= existing_position.stop_price:
                        stop_exit_price = float(latest_candle.open)
                    else:
                        stop_exit_price = existing_position.stop_price

                close_result = self.close(
                    symbol=symbol,
                    exit_price=stop_exit_price,
                    timestamp=timestamp,
                    exit_reason="stop loss",
                )

                return close_result

            try:
                latest_close = float(latest_candle.close)
            except (AttributeError, TypeError, ValueError):
                latest_close = 0.0
            if latest_close > 0.0:
                self._maybe_apply_breakeven_stop(
                    position=existing_position,
                    latest_close=latest_close,
                )

        signal = strategy.generate_signal(
            symbol=symbol,
            candles=candle_objects,
        )

        if signal.side == "FLAT":
            return RunnerResult(
                action="HOLD",
                execution=None,
                reason="strategy returned FLAT",
            )

        if signal.side == "CLOSE":
            if not self.execution_engine.position_manager.has_position(symbol):
                return RunnerResult(
                    action="HOLD",
                    execution=None,
                    reason="strategy returned CLOSE with no open position",
                )

            try:
                exit_price = float(candle_objects[-1].close)
            except (AttributeError, TypeError, ValueError):
                return RunnerResult(
                    action="REJECT",
                    execution=None,
                    reason="invalid latest candle close",
                )

            return self.close(
                symbol=symbol,
                exit_price=exit_price,
                timestamp=timestamp,
                exit_reason="strategy exit",
            )

        if signal.side not in {"LONG", "SHORT"}:
            return RunnerResult(
                action="REJECT",
                execution=None,
                reason=f"invalid strategy signal: {signal}",
            )

        if signal.atr is None:
            return RunnerResult(
                action="REJECT",
                execution=None,
                reason="strategy signal is missing ATR",
            )

        # Calculate the stop price using the signal metadata.
        stop_price = self.stop_policy.calculate(
            side=signal.side,
            entry_price=signal.price,
            atr=signal.atr,
        )

        latest_candle = candle_objects[-1]

        # Legacy (non-deferred) flow: use the latest candle close as the
        # entry price and execute immediately.
        try:
            entry_price = float(latest_candle.close)
        except (AttributeError, TypeError, ValueError):
            return RunnerResult(
                action="REJECT",
                execution=None,
                reason="invalid latest candle close",
            )

        if self.execution_engine.position_manager.has_position(symbol):
            position = self.execution_engine.position_manager.get_position(symbol)

            if position is not None and position.side == signal.side:
                return RunnerResult(
                    action="HOLD",
                    execution=None,
                    reason="existing position matches signal",
                )

            if position is not None:
                gate_block = self._check_reversal_gate(
                    position=position,
                    entry_price=entry_price,
                    timestamp=timestamp,
                )
                if gate_block is not None:
                    return gate_block

            close_result = self.close(
                symbol=symbol,
                exit_price=entry_price,
                timestamp=timestamp,
                exit_reason="strategy reversal",
            )

            if close_result.execution is None:
                return close_result

            if not close_result.execution.result.success:
                return close_result

        return self.open(
            symbol=symbol,
            side=signal.side,
            entry_price=entry_price,
            stop_price=stop_price,
            timestamp=timestamp,
        )


    # ------------------------------------------------------------------
    # Deferred (strict next-candle) execution
    # ------------------------------------------------------------------
    #
    # Contract:
    #   * A signal from closed candle S is persisted as an intent.
    #   * It may execute only at the OPEN of the immediate successor
    #     S + timeframe, and only when that candle is the newest candle in
    #     the batch. Otherwise it EXPIRES; it is never executed on a
    #     historical candle, one candle late, or at the current price.
    #   * Every execution is claimed (PENDING -> EXECUTING) before any order
    #     is sent, uses deterministic order/trade ids derived from the
    #     intent id, and is never blindly retried: an ambiguous outcome
    #     leaves the intent EXECUTING for startup reconciliation.
    #   * All orders still go through ExecutionEngine, i.e. through the
    #     RiskManager and the broker's validations.

    def _reject(self, reason: str) -> RunnerResult:
        return RunnerResult(action="REJECT", execution=None, reason=reason)

    def _validate_deferred_batch(
        self,
        candles: list[Candle],
        timestamp: datetime,
    ) -> RunnerResult | None:
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            return self._reject(
                "deferred execution requires a timezone-aware timestamp"
            )

        previous = None

        for candle in candles:
            candle_ts = candle.timestamp

            if (
                not isinstance(candle_ts, datetime)
                or candle_ts.tzinfo is None
                or candle_ts.utcoffset() is None
            ):
                return self._reject(
                    "deferred execution requires timezone-aware candle "
                    "timestamps"
                )

            if previous is not None and candle_ts <= previous:
                return self._reject(
                    "candles must be strictly chronological (oldest first) "
                    "with unique timestamps"
                )

            previous = candle_ts

        latest = candles[-1]

        if any(c.timeframe != latest.timeframe for c in candles):
            return self._reject("candles must share a single timeframe")

        try:
            timeframe_to_timedelta(latest.timeframe)
        except ValueError:
            return self._reject(
                f"unsupported candle timeframe for deferred execution: "
                f"{latest.timeframe!r}"
            )

        try:
            values = [
                float(latest.open),
                float(latest.high),
                float(latest.low),
                float(latest.close),
            ]
        except (AttributeError, TypeError, ValueError):
            return self._reject("invalid latest candle range")

        if not all(math.isfinite(v) and v > 0 for v in values):
            return self._reject("invalid latest candle range")

        open_p, high_p, low_p, close_p = values
        if high_p < max(open_p, close_p) or low_p > min(open_p, close_p):
            return self._reject("inconsistent latest candle OHLC range")

        return None

    def _find_stop_breach(self, position, candles: list[Candle]):
        """
        First candle, oldest first, from the position's entry candle onward
        whose range touched the stop. Scanning from the entry candle means
        the entry bar itself and any candles missed while the process was
        down are evaluated, independent of polling cadence.
        """
        entry_time = position.entry_time

        if entry_time.tzinfo is None or entry_time.utcoffset() is None:
            entry_time = entry_time.replace(tzinfo=timezone.utc)
        else:
            entry_time = entry_time.astimezone(timezone.utc)

        scan = [c for c in candles if c.timestamp >= entry_time]

        for candle in scan:
            if self.stop_policy.is_triggered(
                side=position.side,
                stop_price=position.stop_price,
                high=float(candle.high),
                low=float(candle.low),
            ):
                return candle

        return None

    def _stop_exit_price(self, position, candle: Candle) -> float:
        # Gap through the stop fills at the open (existing paper behavior,
        # which is deliberately more conservative than Backtest, which
        # fills at the stop level; see execution_policy.py).
        if position.side == "LONG" and candle.open <= position.stop_price:
            return float(candle.open)

        if position.side == "SHORT" and candle.open >= position.stop_price:
            return float(candle.open)

        return float(position.stop_price)

    def _close_on_stop(self, position, candle: Candle) -> RunnerResult:
        order_id = (
            f"stop:{position.trade_id}" if position.trade_id else None
        )

        return self.close(
            symbol=position.symbol,
            exit_price=self._stop_exit_price(position, candle),
            timestamp=candle.timestamp,
            exit_reason="stop loss",
            order_id=order_id,
        )

    def _finish_intent(
        self,
        intent_id: str,
        status: str,
        reason: str,
        *,
        closed_trade_id: str | None = None,
        executed_at: datetime | None = None,
        trade_id: str | None = None,
    ) -> None:
        intent_manager.update_status(
            intent_id=intent_id,
            status=status,
            reason=reason,
            closed_trade_id=closed_trade_id,
            executed_at=executed_at,
            trade_id=trade_id,
        )

    def _process_candles_deferred(
        self,
        *,
        symbol: str,
        candle_objects: list[Candle],
        strategy,
        timestamp: datetime,
    ) -> RunnerResult:
        rejection = self._validate_deferred_batch(candle_objects, timestamp)

        if rejection is not None:
            return rejection

        latest = candle_objects[-1]
        step = timeframe_to_timedelta(latest.timeframe)
        position_manager = self.execution_engine.position_manager

        # Fail closed: an EXECUTING intent means an earlier execution may or
        # may not have reached the broker. Nothing new runs until startup
        # reconciliation resolves it.
        for stuck in intent_manager.load_pending_intents(status="EXECUTING"):
            if stuck.symbol == symbol:
                return self._reject(
                    f"intent {stuck.intent_id} is EXECUTING with an unknown "
                    f"outcome; reconcile before processing more candles"
                )

        # --- 1. Stop-loss on an existing position (stop-first priority) ---
        stop_result: RunnerResult | None = None
        stopped_on_latest = False

        existing = position_manager.get_position(symbol)

        if existing is not None:
            if existing.stop_price is None:
                return self._reject("existing position is missing stop price")

            breach = self._find_stop_breach(existing, candle_objects)

            if breach is not None:
                stop_result = self._close_on_stop(existing, breach)

                if (
                    stop_result.execution is None
                    or not stop_result.execution.result.success
                ):
                    return stop_result

                stopped_on_latest = breach.timestamp == latest.timestamp
            else:
                try:
                    latest_close = float(latest.close)
                except (AttributeError, TypeError, ValueError):
                    latest_close = 0.0
                if latest_close > 0.0:
                    self._maybe_apply_breakeven_stop(
                        position=existing,
                        latest_close=latest_close,
                    )

        # --- 2. Pending intents: execute the eligible one, expire stale ---
        primary: RunnerResult | None = None

        pending = [
            i
            for i in intent_manager.load_pending_intents(status="PENDING")
            if i.symbol == symbol
        ]

        for intent in pending:
            decision = evaluate_intent_eligibility(
                source_candle_timestamp=intent.source_candle_timestamp,
                latest_candle_timestamp=latest.timestamp,
                timeframe_step=step,
            )

            if decision.action == EXPIRE:
                self._finish_intent(
                    intent.intent_id, "EXPIRED", decision.reason
                )
                continue

            if decision.action != EXECUTE:
                continue

            if stopped_on_latest:
                # Backtest parity: a position stopped out on the execution
                # candle skips the entry that candle.
                self._finish_intent(
                    intent.intent_id,
                    "EXPIRED",
                    "position was stopped out on the execution candle; "
                    "entry skipped",
                )
                continue

            primary = self._execute_intent(intent, latest)

            if primary.action == "RECONCILE_REQUIRED":
                return primary

        # --- 3. Evaluate the newest closed candle (never skipped) ---
        signal_result = self._evaluate_signal_deferred(
            symbol=symbol,
            candle_objects=candle_objects,
            strategy=strategy,
            timestamp=timestamp,
        )

        headline = primary or stop_result

        if headline is None:
            return signal_result

        if signal_result.action == "PERSISTED_INTENT":
            return RunnerResult(
                action=headline.action,
                execution=headline.execution,
                reason=f"{headline.reason}; {signal_result.reason}",
            )

        return headline

    def _evaluate_signal_deferred(
        self,
        *,
        symbol: str,
        candle_objects: list[Candle],
        strategy,
        timestamp: datetime,
    ) -> RunnerResult:
        latest = candle_objects[-1]

        signal = strategy.generate_signal(
            symbol=symbol,
            candles=candle_objects,
        )

        if signal.side == "FLAT":
            return RunnerResult(
                action="HOLD",
                execution=None,
                reason="strategy returned FLAT",
            )

        if signal.side not in {"LONG", "SHORT", "CLOSE"}:
            return self._reject(f"invalid strategy signal: {signal}")

        if signal.atr is None:
            return self._reject("strategy signal is missing ATR")

        try:
            atr_ok = math.isfinite(float(signal.atr)) and signal.atr > 0
        except (TypeError, ValueError):
            atr_ok = False

        if not atr_ok:
            return self._reject("strategy signal has an invalid ATR")

        position = self.execution_engine.position_manager.get_position(
            symbol
        )

        if signal.side == "CLOSE" and position is None:
            return RunnerResult(
                action="HOLD",
                execution=None,
                reason="strategy returned CLOSE with no open position",
            )

        if position is not None and position.side == signal.side:
            return RunnerResult(
                action="HOLD",
                execution=None,
                reason="existing position matches signal",
            )

        try:
            intent_manager.create_intent(
                symbol=symbol,
                side=signal.side,
                decision_timestamp=timestamp,
                source_candle_timestamp=latest.timestamp,
                atr=signal.atr,
                reason="strategy_signal",
            )
        except DuplicateIntentError:
            return RunnerResult(
                action="HOLD",
                execution=None,
                reason="intent already exists",
            )

        return RunnerResult(
            action="PERSISTED_INTENT",
            execution=None,
            reason="pending intent persisted",
        )

    def _execute_intent(self, intent, latest: Candle) -> RunnerResult:
        """
        Execute one eligible intent at `latest`'s OPEN. `latest` is, by the
        eligibility rule, the immediate successor of the intent's source
        candle.
        """
        symbol = intent.symbol
        position_manager = self.execution_engine.position_manager
        existing = position_manager.get_position(symbol)

        if intent.side == "CLOSE":
            if existing is None:
                self._finish_intent(
                    intent.intent_id,
                    "CANCELLED",
                    "no open position to close",
                )
                return RunnerResult(
                    action="INTENT_CANCELLED",
                    execution=None,
                    reason="no open position to close",
                )

            exit_price = float(latest.open)
            if not intent_manager.claim_for_execution(intent.intent_id):
                return RunnerResult(
                    action="HOLD",
                    execution=None,
                    reason="intent is no longer pending",
                )

            close_result = self.close(
                symbol=symbol,
                exit_price=exit_price,
                timestamp=latest.timestamp,
                exit_reason="strategy exit",
                order_id=f"{intent.intent_id}:close",
            )
            close_execution = close_result.execution

            if close_execution is not None and close_execution.result.replayed:
                return RunnerResult(
                    action="RECONCILE_REQUIRED",
                    execution=close_execution,
                    reason=close_result.reason,
                )

            if close_execution is None or not close_execution.result.success:
                reason = f"strategy exit close failed: {close_result.reason}"
                self._finish_intent(intent.intent_id, "FAILED", reason)
                return RunnerResult(
                    action="INTENT_FAILED",
                    execution=close_execution,
                    reason=reason,
                )

            self._finish_intent(
                intent.intent_id,
                "EXECUTED",
                "close intent executed",
                closed_trade_id=close_execution.trade_id,
            )
            return RunnerResult(
                action="INTENT_EXECUTED",
                execution=close_execution,
                reason="close intent executed",
            )

        if existing is not None and existing.side == intent.side:
            self._finish_intent(
                intent.intent_id,
                "CANCELLED",
                "a position on the intent's side already exists",
            )

            return RunnerResult(
                action="INTENT_CANCELLED",
                execution=None,
                reason="position already matches intent side",
            )

        entry_price = float(latest.open)

        # Validate everything that can fail BEFORE claiming or sending any order.
        # If validation fails pre-claim, the intent remains PENDING.
        try:
            stop_price = self.stop_policy.calculate(
                side=intent.side,
                entry_price=entry_price,
                atr=intent.atr,
            )
        except (ValueError, TypeError) as exc:
            return RunnerResult(
                action="INTENT_FAILED",
                execution=None,
                reason=f"stop could not be calculated: {exc}",
            )

        if existing is not None and existing.side != intent.side:
            gate_block = self._check_reversal_gate(
                position=existing,
                entry_price=entry_price,
                timestamp=latest.timestamp,
            )
            if gate_block is not None:
                self._finish_intent(
                    intent.intent_id,
                    "CANCELLED",
                    gate_block.reason,
                )
                return RunnerResult(
                    action="INTENT_CANCELLED",
                    execution=None,
                    reason=gate_block.reason,
                )

        # Exactly one caller can win this claim; after it, a crash leaves
        # the intent EXECUTING (never silently PENDING again).
        if not intent_manager.claim_for_execution(intent.intent_id):
            return RunnerResult(
                action="HOLD",
                execution=None,
                reason="intent is no longer pending",
            )

        closed_trade_id: str | None = None

        # --- reversal: close the opposite position first ---
        if existing is not None:
            close_result = self.close(
                symbol=symbol,
                exit_price=entry_price,
                timestamp=latest.timestamp,
                exit_reason="strategy reversal",
                order_id=f"{intent.intent_id}:close",
            )

            close_execution = close_result.execution

            if close_execution is not None and close_execution.result.replayed:
                return RunnerResult(
                    action="RECONCILE_REQUIRED",
                    execution=close_execution,
                    reason=close_result.reason,
                )

            if close_execution is None or not close_execution.result.success:
                reason = f"reversal close failed: {close_result.reason}"

                self._finish_intent(intent.intent_id, "FAILED", reason)

                return RunnerResult(
                    action="INTENT_FAILED",
                    execution=close_execution,
                    reason=reason,
                )

            closed_trade_id = close_execution.trade_id

        # --- open the new position ---
        open_execution: TradeExecution | None = None
        try:
            open_execution = self.execution_engine.open_position(
                symbol=symbol,
                side=intent.side,
                entry_price=entry_price,
                stop_price=stop_price,
                timestamp=latest.timestamp,
                order_id=f"{intent.intent_id}:open",
                trade_id=intent.intent_id,
            )
        except (ValueError, TypeError) as exc:
            # Catch expected validation errors (e.g., zero equity) so the intent
            # is marked FAILED instead of being left EXECUTING.
            reason = f"open position failed: {exc}"
            if closed_trade_id is not None:
                reason = (
                    f"reversal close completed (trade {closed_trade_id}); "
                    f"open rejected: {reason}"
                )
            self._finish_intent(
                intent.intent_id,
                "FAILED",
                reason,
                closed_trade_id=closed_trade_id,
            )
            return RunnerResult(
                action="INTENT_FAILED",
                execution=None,
                reason=reason,
            )

        if open_execution.result.replayed:
            return RunnerResult(
                action="RECONCILE_REQUIRED",
                execution=open_execution,
                reason=open_execution.result.reason,
            )

        if not open_execution.result.success:
            reason = open_execution.result.reason

            if closed_trade_id is not None:
                reason = (
                    f"reversal close completed (trade {closed_trade_id}); "
                    f"open rejected: {reason}"
                )

            self._finish_intent(
                intent.intent_id,
                "FAILED",
                reason,
                closed_trade_id=closed_trade_id,
            )

            return RunnerResult(
                action="INTENT_FAILED",
                execution=open_execution,
                reason=reason,
            )

        self._finish_intent(
            intent.intent_id,
            "EXECUTED",
            "executed at the successor candle open",
            executed_at=latest.timestamp,
            trade_id=open_execution.trade_id,
            closed_trade_id=closed_trade_id,
        )

        reason = "pending intent executed"

        # --- entry-bar stop: the execution candle's own range counts ---
        if self.stop_policy.is_triggered(
            side=intent.side,
            stop_price=stop_price,
            high=float(latest.high),
            low=float(latest.low),
        ):
            stop_close = self.close(
                symbol=symbol,
                exit_price=stop_price,
                timestamp=latest.timestamp,
                exit_reason="stop loss",
                order_id=f"{intent.intent_id}:stop",
            )

            if (
                stop_close.execution is not None
                and stop_close.execution.result.success
            ):
                reason = "pending intent executed and stopped out on the execution candle"
            else:
                reason = (
                    "pending intent executed; entry-bar stop close failed: "
                    f"{stop_close.reason}"
                )

        return RunnerResult(
            action="INTENT_EXECUTED",
            execution=open_execution,
            reason=reason,
        )
