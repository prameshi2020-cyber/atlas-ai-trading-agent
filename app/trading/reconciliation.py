"""
Startup reconciliation for deferred execution.

A process can die between any two of the writes an execution performs
(intent claim, broker order + ledger, position record, risk state, journal
row, intent status). Each broker order carries a deterministic id and is
recorded in a ledger in the SAME transaction as the cash/position update,
so the ledger answers "did the broker apply this order?" with certainty.
The journal row is written LAST when a trade closes.

Policy (fail closed):

  * An EXECUTING intent is resolved ONLY from evidence in the broker
    ledger, the position records and the trade journal. It returns to
    PENDING only when the ledger proves that none of its orders was
    applied. It is never blindly retried.
  * Every deterministic order in the ledger (`<intent>:open`,
    `<intent>:close`, `<intent>:stop`, `stop:<trade>`) is checked against
    the position and journal lifecycle it implies, whatever status its
    intent has reached, so a crash AFTER an intent became EXECUTED (for
    example during the execution-candle stop) cannot leave an incomplete
    trade record unnoticed.
  * Contradictory or incomplete evidence raises ReconciliationError and
    changes nothing for that trade. Startup must abort; a human decides.
    Nothing is repaired or re-sent automatically.
  * Broker holdings and position records must agree before trading starts.

Trade lifecycle matrix for a trade `T` whose open order is FILLED:

    position record (trade_id == T)   journal rows for T   verdict
    -------------------------------   ------------------   ---------------
    present                           none                 OPEN, consistent
    absent                            exactly one          CLOSED, consistent
    present                           any                  CONTRADICTION
    absent                            none                 INCOMPLETE
    absent                            more than one        CONTRADICTION

    A FILLED stop order for T additionally requires (a) a FILLED open order
    `T:open` for the same trade, whose symbol, opposite side and time agree
    with the stop, and (b) the CLOSED row of the matrix, with a journal row
    that agrees with the stop (exit reason, time, price and quantity). A FILLED reversal close requires exactly
    one matching journal row.

reconcile_trading_state() is idempotent: running it twice yields the same
final state.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime

from app.database.models import load_broker_order, load_broker_orders
from app.trading import intent_manager
from app.trading.journal import load_all_trades


class ReconciliationError(RuntimeError):
    """Trading state cannot be reconciled safely; startup must abort."""


@dataclass(slots=True)
class ReconciliationAction:
    intent_id: str
    outcome: str  # RELEASED | EXECUTED | FAILED
    detail: str


@dataclass(slots=True)
class ReconciliationReport:
    actions: list[ReconciliationAction] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.actions)


_OPEN_ID = re.compile(r"^(?P<key>[^:]+):open$")
_CLOSE_ID = re.compile(r"^(?P<key>[^:]+):close$")
_ENTRY_STOP_ID = re.compile(r"^(?P<key>[^:]+):stop$")
_SCAN_STOP_ID = re.compile(r"^stop:(?P<key>.+)$")


def _close(a: float, b: float) -> bool:
    return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-9)


def _same_instant(a, b) -> bool:
    """Equal instants; a naive/aware mix is a mismatch, never a guess."""
    try:
        return a == b
    except TypeError:
        return False


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _journal_rows_for(trade_id: str, journal: list[dict]) -> list[dict]:
    return [row for row in journal if row["trade_id"] == trade_id]


def _find_reversal_close_trade(intent, close_order: dict, journal: list[dict]):
    """
    The journal row written by this intent's reversal close: same symbol,
    exit reason 'strategy reversal', exit time equal to the close order's
    timestamp. Exactly one match is required.
    """
    close_time = _ts(close_order["timestamp"])

    matches = [
        row
        for row in journal
        if row["symbol"] == intent.symbol
        and row["exit_reason"] == "strategy reversal"
        and _same_instant(_ts(row["exit_time"]), close_time)
    ]

    return matches[0] if len(matches) == 1 else None


def _trade_orders(trade_id: str) -> tuple[dict | None, list[dict]]:
    """FILLED open order and FILLED stop orders recorded for `trade_id`."""
    open_order = load_broker_order(f"{trade_id}:open")

    if open_order is not None and open_order["status"] != "FILLED":
        open_order = None

    stops = [
        order
        for order in (
            load_broker_order(f"{trade_id}:stop"),
            load_broker_order(f"stop:{trade_id}"),
        )
        if order is not None and order["status"] == "FILLED"
    ]

    return open_order, stops


def _side_matches(position_or_row_side: str, order_side: str) -> bool:
    return (position_or_row_side == "LONG") == (order_side == "BUY")


def _verify_open_agrees_with_position(trade_id, open_order, position) -> None:
    problems = []

    if position.symbol != open_order["symbol"]:
        problems.append("symbol")

    if not _side_matches(position.side, open_order["side"]):
        problems.append("side")

    if not _close(position.quantity, open_order["quantity"]):
        problems.append(
            f"quantity ({position.quantity} vs {open_order['quantity']})"
        )

    if not _close(position.entry_price, open_order["price"]):
        problems.append(
            f"entry price ({position.entry_price} vs {open_order['price']})"
        )

    if not _same_instant(position.entry_time, _ts(open_order["timestamp"])):
        problems.append("entry time")

    if problems:
        raise ReconciliationError(
            f"trade {trade_id}: the open position record disagrees with "
            f"broker order {trade_id}:open on " + ", ".join(problems)
        )


def _verify_open_agrees_with_journal(trade_id, open_order, row) -> None:
    problems = []

    if row["symbol"] != open_order["symbol"]:
        problems.append("symbol")

    if not _side_matches(row["side"], open_order["side"]):
        problems.append("side")

    if not _close(row["quantity"], open_order["quantity"]):
        problems.append(
            f"quantity ({row['quantity']} vs {open_order['quantity']})"
        )

    if not _close(row["entry_price"], open_order["price"]):
        problems.append(
            f"entry price ({row['entry_price']} vs {open_order['price']})"
        )

    if not _same_instant(_ts(row["entry_time"]), _ts(open_order["timestamp"])):
        problems.append("entry time")

    if problems:
        raise ReconciliationError(
            f"trade {trade_id}: the journal row disagrees with broker order "
            f"{trade_id}:open on " + ", ".join(problems)
        )


def _verify_stop_agrees_with_open(trade_id, open_order, stop_order) -> None:
    """
    A stop order closes the trade the open order created: same symbol, the
    opposite side, and not before the open.
    """
    problems = []

    if stop_order["symbol"] != open_order["symbol"]:
        problems.append(
            f"symbol ({stop_order['symbol']} vs {open_order['symbol']})"
        )

    expected_side = "SELL" if open_order["side"] == "BUY" else "BUY"

    if stop_order["side"] != expected_side:
        problems.append(
            f"side ({stop_order['side']}; a {open_order['side']} open "
            f"requires a {expected_side} close)"
        )

    if _ts(stop_order["timestamp"]) < _ts(open_order["timestamp"]):
        problems.append("time (the stop precedes the open order)")

    if problems:
        raise ReconciliationError(
            f"trade {trade_id}: stop order {stop_order['order_id']} "
            f"contradicts open order {trade_id}:open on "
            + ", ".join(problems)
        )


def _verify_stop_agrees_with_journal(trade_id, stop_order, row) -> None:
    problems = []

    if row["exit_reason"] != "stop loss":
        problems.append(f"exit reason ({row['exit_reason']!r})")

    if not _same_instant(_ts(row["exit_time"]), _ts(stop_order["timestamp"])):
        problems.append("exit time")

    if not _close(row["exit_price"], stop_order["price"]):
        problems.append(
            f"exit price ({row['exit_price']} vs {stop_order['price']})"
        )

    if not _close(row["quantity"], stop_order["quantity"]):
        problems.append(
            f"quantity ({row['quantity']} vs {stop_order['quantity']})"
        )

    if problems:
        raise ReconciliationError(
            f"trade {trade_id}: the journal row disagrees with stop order "
            f"{stop_order['order_id']} on " + ", ".join(problems)
        )


def _verify_trade(
    trade_id: str,
    *,
    open_order: dict | None,
    stop_orders: list[dict],
    position,
    rows: list[dict],
    intent_label: str | None = None,
) -> None:
    """
    Check one trade's broker orders against its position record and journal
    rows. Raises ReconciliationError on anything but a complete, consistent
    lifecycle (see the matrix in the module docstring).
    """
    label = f"intent {intent_label}" if intent_label else f"trade {trade_id}"

    if len(stop_orders) > 1:
        raise ReconciliationError(
            f"trade {trade_id}: more than one stop order was applied "
            f"({', '.join(o['order_id'] for o in stop_orders)})"
        )

    if len(rows) > 1:
        raise ReconciliationError(
            f"trade {trade_id}: {len(rows)} journal rows exist for a single "
            f"trade; the journal is contradictory"
        )

    if position is not None and rows:
        raise ReconciliationError(
            f"trade {trade_id}: a position record is still open AND a "
            f"journal row exists; a trade cannot be both open and closed"
        )

    # --- a stop order was applied: the trade must be fully CLOSED ----------
    if stop_orders:
        stop = stop_orders[0]

        # A stop closes a trade; without its FILLED open order there is no
        # evidence the trade ever existed at the broker (a REVERSED or absent
        # open order both count as missing). A stop plus a matching journal
        # row must never be accepted on their own.
        if open_order is None:
            raise ReconciliationError(
                f"trade {trade_id}: stop order {stop['order_id']} was "
                f"applied but there is no FILLED open order "
                f"{trade_id}:open for the same trade; the stop has no "
                f"originating order. Resolve it manually before restarting."
            )

        _verify_stop_agrees_with_open(trade_id, open_order, stop)

        if position is not None:
            raise ReconciliationError(
                f"trade {trade_id}: stop order {stop['order_id']} was "
                f"applied by the broker but the position record is still "
                f"open (crash before the position was closed). Resolve it "
                f"manually before restarting."
            )

        if not rows:
            raise ReconciliationError(
                f"trade {trade_id}: stop order {stop['order_id']} was "
                f"applied and the position is closed, but there is no "
                f"journal row (crash before the trade was journaled); the "
                f"trade record is incomplete. Resolve it manually before "
                f"restarting."
            )

        _verify_stop_agrees_with_journal(trade_id, stop, rows[0])

    # --- the open order was applied ----------------------------------------
    if open_order is not None:
        if position is None and not rows:
            raise ReconciliationError(
                f"{label}: the broker applied order {trade_id}:open but "
                f"there is neither a position record nor a journal row for "
                f"trade {trade_id}. The outcome is ambiguous; resolve it "
                f"manually before restarting."
            )

        if position is not None:
            _verify_open_agrees_with_position(trade_id, open_order, position)

        if rows:
            _verify_open_agrees_with_journal(trade_id, open_order, rows[0])


def _reconcile_intent(intent, position_manager, journal: list[dict]):
    iid = intent.intent_id

    open_order = load_broker_order(f"{iid}:open")
    close_order = load_broker_order(f"{iid}:close")

    open_filled = open_order is not None and open_order["status"] == "FILLED"
    close_filled = close_order is not None and close_order["status"] == "FILLED"

    # --- Nothing reached the broker: proof of non-execution -----------------
    if open_order is None and close_order is None:
        intent_manager.release_unexecuted_intent(
            intent_id=iid,
            proof=(
                f"no broker ledger entry for {iid}:open or {iid}:close"
            ),
        )

        return ReconciliationAction(
            iid,
            "RELEASED",
            "no order was applied; intent returned to PENDING for the "
            "normal eligibility check",
        )

    # --- An order id was burned by an in-process rollback ------------------
    if (open_order is not None and open_order["status"] == "REVERSED") or (
        close_order is not None and close_order["status"] == "REVERSED"
    ):
        intent_manager.update_status(
            intent_id=iid,
            status="FAILED",
            reason=(
                "an order of this intent was reversed after a failure; its "
                "order id cannot be reused"
            ),
        )

        return ReconciliationAction(
            iid, "FAILED", "order reversed before the crash"
        )

    position = position_manager.get_position(intent.symbol)
    own_position = (
        position if position is not None and position.trade_id == iid else None
    )

    # --- The open leg was applied ------------------------------------------
    if open_filled:
        _, stop_orders = _trade_orders(iid)

        # The full lifecycle must be consistent: an open trade needs its
        # position record and no journal row; a closed trade needs exactly
        # one agreeing journal row. Anything else fails closed.
        _verify_trade(
            iid,
            open_order=open_order,
            stop_orders=stop_orders,
            position=own_position,
            rows=_journal_rows_for(iid, journal),
            intent_label=iid,
        )

        closed_trade_id = None

        if close_filled:
            closed = _find_reversal_close_trade(intent, close_order, journal)

            if closed is None:
                raise ReconciliationError(
                    f"intent {iid}: reversal close order {iid}:close was "
                    f"applied but its journal row cannot be identified "
                    f"uniquely. Resolve it manually before restarting."
                )

            closed_trade_id = closed["trade_id"]

        intent_manager.update_status(
            intent_id=iid,
            status="EXECUTED",
            executed_at=_ts(open_order["timestamp"]),
            trade_id=iid,
            closed_trade_id=closed_trade_id,
            reason="reconciled after restart: execution completed",
        )

        return ReconciliationAction(
            iid,
            "EXECUTED",
            "broker order, position/journal records agree",
        )

    # --- Only the reversal close was applied -------------------------------
    if close_filled and open_order is None:
        closed = _find_reversal_close_trade(intent, close_order, journal)

        if closed is None or position is not None:
            raise ReconciliationError(
                f"intent {iid}: reversal close {iid}:close was applied by "
                f"the broker but the position/journal records do not show a "
                f"completed close (position record present="
                f"{position is not None}, matching journal row found="
                f"{closed is not None}). Resolve it manually before "
                f"restarting."
            )

        intent_manager.update_status(
            intent_id=iid,
            status="FAILED",
            closed_trade_id=closed["trade_id"],
            reason=(
                "process stopped after the reversal close was applied; the "
                "open leg never executed and is not retried on a later "
                "candle"
            ),
        )

        return ReconciliationAction(
            iid,
            "FAILED",
            "reversal close preserved; open leg not executed",
        )

    raise ReconciliationError(
        f"intent {iid}: unrecognised ledger state "
        f"(open={open_order}, close={close_order})"
    )


def _verify_order_lifecycles(position_manager, journal: list[dict]) -> None:
    """
    Sweep every deterministic FILLED order in the ledger, whatever status its
    intent has reached, and check the lifecycle it implies.
    """
    positions_by_trade = {
        p.trade_id: p
        for p in position_manager.all_positions()
        if p.trade_id is not None
    }

    trade_ids: set[str] = set()
    reversal_closes: list[dict] = []

    for order in load_broker_orders():
        if order["status"] != "FILLED":
            continue

        order_id = order["order_id"]

        for pattern in (_OPEN_ID, _ENTRY_STOP_ID, _SCAN_STOP_ID):
            match = pattern.match(order_id)

            if match:
                trade_ids.add(match.group("key"))
                break
        else:
            if _CLOSE_ID.match(order_id):
                reversal_closes.append(order)

    for trade_id in sorted(trade_ids):
        open_order, stop_orders = _trade_orders(trade_id)

        if open_order is not None:
            try:
                intent = intent_manager.get_intent(trade_id)
            except intent_manager.IntentNotFound:
                raise ReconciliationError(
                    f"broker order {trade_id}:open exists but no intent "
                    f"{trade_id} does; the ledger and intents are "
                    f"inconsistent"
                ) from None

            if intent.status != "EXECUTED":
                raise ReconciliationError(
                    f"intent {trade_id} is {intent.status} but its open "
                    f"order {trade_id}:open was applied by the broker"
                )

        _verify_trade(
            trade_id,
            open_order=open_order,
            stop_orders=stop_orders,
            position=positions_by_trade.get(trade_id),
            rows=_journal_rows_for(trade_id, journal),
        )

    for order in reversal_closes:
        matches = [
            row
            for row in journal
            if row["symbol"] == order["symbol"]
            and row["exit_reason"] == "strategy reversal"
            and _same_instant(_ts(row["exit_time"]), _ts(order["timestamp"]))
        ]

        if len(matches) != 1:
            raise ReconciliationError(
                f"reversal close order {order['order_id']} was applied but "
                f"{len(matches)} matching journal rows exist (exactly one is "
                f"required); the trade record is incomplete. Resolve it "
                f"manually before restarting."
            )

        row = matches[0]

        if not _close(row["exit_price"], order["price"]) or not _close(
            row["quantity"], order["quantity"]
        ):
            raise ReconciliationError(
                f"reversal close order {order['order_id']} disagrees with "
                f"its journal row on exit price or quantity"
            )


def _check_holdings_agree(broker, position_manager) -> None:
    problems: list[str] = []

    records = {p.symbol: p for p in position_manager.all_positions()}

    held = {
        symbol: quantity
        for symbol, quantity in broker.positions.items()
        if not math.isclose(quantity, 0.0, abs_tol=1e-12)
    }

    for symbol, quantity in held.items():
        record = records.get(symbol)

        if record is None:
            problems.append(
                f"{symbol}: broker holds {quantity} but no position record "
                f"exists"
            )
            continue

        expected = record.quantity if record.side == "LONG" else -record.quantity

        if not math.isclose(quantity, expected, rel_tol=1e-9, abs_tol=1e-9):
            problems.append(
                f"{symbol}: broker holds {quantity} but the position record "
                f"implies {expected}"
            )

    for symbol, record in records.items():
        if symbol not in held:
            problems.append(
                f"{symbol}: position record exists ({record.side} "
                f"{record.quantity}) but the broker holds nothing"
            )

    if problems:
        raise ReconciliationError(
            "broker and position records disagree: " + "; ".join(problems)
        )


def reconcile_trading_state(
    *,
    broker,
    position_manager,
) -> ReconciliationReport:
    """
    1. Resolve ambiguous (EXECUTING) intents from ledger evidence.
    2. Verify the lifecycle of every deterministic ledger order against the
       position records and journal (covers crashes after an intent became
       EXECUTED, such as during the execution-candle stop).
    3. Verify that broker holdings and position records agree.

    Raises ReconciliationError, leaving the offending data untouched, when
    it cannot do so safely.
    """
    report = ReconciliationReport()

    journal = load_all_trades()

    for intent in intent_manager.load_pending_intents(status="EXECUTING"):
        report.actions.append(
            _reconcile_intent(intent, position_manager, journal)
        )

    _verify_order_lifecycles(position_manager, journal)

    _check_holdings_agree(broker, position_manager)

    return report
