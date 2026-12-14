import sqlite3
from datetime import datetime

from app.database.connection import get_connection
from app.market.models import Ticker, Candle
from app.trading.models import Position


class IntentSchemaError(RuntimeError):
    """pending_intents cannot be migrated safely (e.g. legacy duplicates)."""


class DuplicateIntentError(sqlite3.IntegrityError):
    """An intent with the same intent_id or (symbol, source candle) exists."""


def initialize_database() -> None:
    connection = get_connection()

    try:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS market_ticks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                price REAL NOT NULL,
                price_change_24h REAL,
                high_24h REAL,
                low_24h REAL,
                volume_24h REAL,
                timestamp TEXT NOT NULL
            )
            """
        )

        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_market_ticks_symbol_timestamp
            ON market_ticks(symbol, timestamp)
            """
        )

        connection.commit()

    finally:
        connection.close()

def save_ticker(ticker: Ticker) -> None:
    connection = get_connection()

    try:
        connection.execute(
            """
            INSERT INTO market_ticks (
                symbol,
                price,
                price_change_24h,
                high_24h,
                low_24h,
                volume_24h,
                timestamp
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ticker.symbol,
                ticker.price,
                ticker.price_change_24h,
                ticker.high_24h,
                ticker.low_24h,
                ticker.volume_24h,
                ticker.timestamp.isoformat(),
            ),
        )

        connection.commit()

    finally:
        connection.close()


def initialize_candle_database() -> None:
    connection = get_connection()

    try:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS market_candles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume REAL NOT NULL,
                timestamp TEXT NOT NULL,
                UNIQUE(symbol, timeframe, timestamp)
            )
            """
        )

        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS
            idx_market_candles_symbol_timeframe_timestamp
            ON market_candles(symbol, timeframe, timestamp)
            """
        )

        connection.commit()

    finally:
        connection.close()

def initialize_position_database() -> None:
    connection = get_connection()

    try:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS positions (
                symbol TEXT PRIMARY KEY,
                trade_id TEXT,
                side TEXT NOT NULL,
                quantity REAL NOT NULL,
                entry_price REAL NOT NULL,
                entry_time TEXT NOT NULL,
                entry_fee REAL NOT NULL,
                stop_price REAL
            )
            """
        )

        columns = connection.execute(
            "PRAGMA table_info(positions)"
        ).fetchall()

        column_names = {
            column["name"]
            for column in columns
        }

        if "stop_price" not in column_names:
            connection.execute(
                """
                ALTER TABLE positions
                ADD COLUMN stop_price REAL
                """
            )

        if "trade_id" not in column_names:
            connection.execute(
                """
                ALTER TABLE positions
                ADD COLUMN trade_id TEXT
                """
            )

        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS
            idx_positions_trade_id
            ON positions(trade_id)
            """
        )

        connection.commit()

    finally:
        connection.close()


def save_position(position: Position) -> None:
    connection = get_connection()

    try:
        connection.execute(
            """
            INSERT INTO positions (
                symbol,
                trade_id,
                side,
                quantity,
                entry_price,
                entry_time,
                entry_fee,
                stop_price
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                trade_id = excluded.trade_id,
                side = excluded.side,
                quantity = excluded.quantity,
                entry_price = excluded.entry_price,
                entry_time = excluded.entry_time,
                entry_fee = excluded.entry_fee,
                stop_price = excluded.stop_price
            """,
            (
                position.symbol,
                position.trade_id,
                position.side,
                position.quantity,
                position.entry_price,
                position.entry_time.isoformat(),
                position.entry_fee,
                position.stop_price,
            ),
        )

        connection.commit()

    finally:
        connection.close()

def delete_position(symbol: str) -> None:
    connection = get_connection()

    try:
        connection.execute(
            """
            DELETE FROM positions
            WHERE symbol = ?
            """,
            (symbol,),
        )

        connection.commit()

    finally:
        connection.close()

def load_positions() -> list[Position]:
    connection = get_connection()

    try:
        rows = connection.execute(
            """
            SELECT
                symbol,
                trade_id,
                side,
                quantity,
                entry_price,
                entry_time,
                entry_fee,
                stop_price
            FROM positions
            ORDER BY entry_time
            """
        ).fetchall()

        return [
            Position(
                symbol=row["symbol"],
                trade_id=row["trade_id"],
                side=row["side"],
                quantity=row["quantity"],
                entry_price=row["entry_price"],
                entry_time=datetime.fromisoformat(
                    row["entry_time"]
                ),
                entry_fee=row["entry_fee"],
                stop_price=row["stop_price"],
            )
            for row in rows
        ]

    finally:
        connection.close()

def save_candle(candle: Candle) -> None:
    connection = get_connection()

    try:
        connection.execute(
            """
            INSERT OR IGNORE INTO market_candles (
                symbol,
                timeframe,
                open,
                high,
                low,
                close,
                volume,
                timestamp
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                candle.symbol,
                candle.timeframe,
                candle.open,
                candle.high,
                candle.low,
                candle.close,
                candle.volume,
                candle.timestamp.isoformat(),
            ),
        )

        connection.commit()

    finally:
        connection.close()


def save_candles(candles: list[Candle]) -> int:
    """
    Save multiple candles.

    Returns the number of newly inserted candles.
    Existing candles are ignored because of the UNIQUE constraint.
    """
    if not candles:
        return 0

    connection = get_connection()

    try:
        inserted = 0

        for candle in candles:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO market_candles (
                    symbol,
                    timeframe,
                    open,
                    high,
                    low,
                    close,
                    volume,
                    timestamp
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    candle.symbol,
                    candle.timeframe,
                    candle.open,
                    candle.high,
                    candle.low,
                    candle.close,
                    candle.volume,
                    candle.timestamp.isoformat(),
                ),
            )

            inserted += cursor.rowcount

        connection.commit()
        return inserted

    finally:
        connection.close()

def load_candles(
    symbol: str,
    timeframe: str = "1m",
) -> list[Candle]:
    connection = get_connection()

    try:
        rows = connection.execute(
            """
            SELECT
                symbol,
                timeframe,
                open,
                high,
                low,
                close,
                volume,
                timestamp
            FROM market_candles
            WHERE symbol = ?
              AND timeframe = ?
            ORDER BY timestamp ASC
            """,
            (
                symbol,
                timeframe,
            ),
        ).fetchall()

        return [
            Candle(
                symbol=row["symbol"],
                timeframe=row["timeframe"],
                open=row["open"],
                high=row["high"],
                low=row["low"],
                close=row["close"],
                volume=row["volume"],
                timestamp=datetime.fromisoformat(
                    row["timestamp"]
                ),
            )
            for row in rows
        ]

    finally:
        connection.close()

def initialize_paper_broker_database() -> None:
    connection = get_connection()

    try:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_account (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                cash REAL NOT NULL
            )
            """
        )

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_positions (
                symbol TEXT PRIMARY KEY,
                quantity REAL NOT NULL
            )
            """
        )

        # Idempotent order ledger. A row is written in the SAME
        # transaction that updates paper_account / paper_positions, so
        # "ledger row exists" <=> "the broker applied this order".
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS broker_orders (
                order_id TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                quantity REAL NOT NULL,
                price REAL NOT NULL,
                fee REAL NOT NULL,
                timestamp TEXT NOT NULL,
                status TEXT NOT NULL
            )
            """
        )

        connection.commit()

    finally:
        connection.close()


def save_paper_broker_state(
    *,
    cash: float,
    positions: dict[str, float],
    order: dict | None = None,
    reversed_order_id: str | None = None,
) -> None:
    """
    Persist broker cash/positions. If `order` is given, its ledger row is
    inserted in the same transaction (a duplicate order_id raises and
    rolls the whole save back). If `reversed_order_id` is given, that
    ledger row is marked REVERSED in the same transaction.
    """
    connection = get_connection()

    try:
        if order is not None:
            connection.execute(
                """
                INSERT INTO broker_orders (
                    order_id, symbol, side, quantity, price, fee,
                    timestamp, status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'FILLED')
                """,
                (
                    order["order_id"],
                    order["symbol"],
                    order["side"],
                    order["quantity"],
                    order["price"],
                    order["fee"],
                    order["timestamp"],
                ),
            )

        if reversed_order_id is not None:
            connection.execute(
                """
                UPDATE broker_orders
                SET status = 'REVERSED'
                WHERE order_id = ?
                """,
                (reversed_order_id,),
            )

        connection.execute(
            """
            INSERT INTO paper_account (
                id,
                cash
            )
            VALUES (1, ?)
            ON CONFLICT(id) DO UPDATE SET
                cash = excluded.cash
            """,
            (cash,),
        )

        connection.execute(
            "DELETE FROM paper_positions"
        )

        for symbol, quantity in positions.items():
            connection.execute(
                """
                INSERT INTO paper_positions (
                    symbol,
                    quantity
                )
                VALUES (?, ?)
                """,
                (symbol, quantity),
            )

        connection.commit()

    finally:
        connection.close()


def load_broker_order(order_id: str) -> dict | None:
    connection = get_connection()

    try:
        row = connection.execute(
            "SELECT * FROM broker_orders WHERE order_id = ?",
            (order_id,),
        ).fetchone()

        return None if row is None else dict(row)

    finally:
        connection.close()


def load_broker_orders() -> list[dict]:
    connection = get_connection()

    try:
        rows = connection.execute(
            "SELECT * FROM broker_orders ORDER BY timestamp, order_id"
        ).fetchall()

        return [dict(row) for row in rows]

    finally:
        connection.close()


def load_paper_broker_state() -> tuple[float, dict[str, float]] | None:
    connection = get_connection()

    try:
        account = connection.execute(
            """
            SELECT cash
            FROM paper_account
            WHERE id = 1
            """
        ).fetchone()

        if account is None:
            return None

        rows = connection.execute(
            """
            SELECT symbol, quantity
            FROM paper_positions
            ORDER BY symbol
            """
        ).fetchall()

        positions = {
            row["symbol"]: row["quantity"]
            for row in rows
        }

        return account["cash"], positions

    finally:
        connection.close()

def initialize_risk_state_database() -> None:
    connection = get_connection()

    try:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS risk_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                equity_peak REAL NOT NULL,
                day_start_equity REAL NOT NULL,
                realized_daily_pnl REAL NOT NULL,
                concurrent_positions INTEGER NOT NULL,
                current_day TEXT,
                halted INTEGER NOT NULL,
                halt_reason TEXT
            )
            """
        )

        risk_columns = {
            column["name"]
            for column in connection.execute(
                "PRAGMA table_info(risk_state)"
            ).fetchall()
        }

        if "last_known_equity" not in risk_columns:
            connection.execute(
                "ALTER TABLE risk_state ADD COLUMN last_known_equity REAL"
            )

        connection.commit()

    finally:
        connection.close()


def initialize_pending_intents_database() -> None:
    """
    Create the pending_intents table for persisted ExecutionIntent rows.
    """
    connection = get_connection()

    try:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_intents (
                intent_id TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                decision_timestamp TEXT NOT NULL,
                source_candle_timestamp TEXT NOT NULL,
                status TEXT NOT NULL,
                atr REAL,
                created_at TEXT NOT NULL,
                executed_at TEXT,
                trade_id TEXT,
                reason TEXT
            )
            """
        )

        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pending_intents_symbol
            ON pending_intents(symbol)
            """
        )

        # Additive migrations (nullable columns only; no data rewrite).
        existing_columns = {
            column["name"]
            for column in connection.execute(
                "PRAGMA table_info(pending_intents)"
            ).fetchall()
        }

        for column_name in (
            "updated_at",
            "executing_at",
            "closed_trade_id",
        ):
            if column_name not in existing_columns:
                connection.execute(
                    f"ALTER TABLE pending_intents "
                    f"ADD COLUMN {column_name} TEXT"
                )

        # Database-enforced idempotency: at most one intent per
        # (symbol, source candle). If legacy rows already violate this,
        # refuse to continue instead of deleting or merging anything.
        duplicates = connection.execute(
            """
            SELECT symbol, source_candle_timestamp, COUNT(*) AS n
            FROM pending_intents
            GROUP BY symbol, source_candle_timestamp
            HAVING COUNT(*) > 1
            """
        ).fetchall()

        if duplicates:
            described = ", ".join(
                f"{row['symbol']}@{row['source_candle_timestamp']} "
                f"(x{row['n']})"
                for row in duplicates[:5]
            )
            raise IntentSchemaError(
                "pending_intents contains duplicate "
                "(symbol, source_candle_timestamp) rows; refusing to "
                "create the uniqueness index. Resolve them manually: "
                + described
            )

        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS
            idx_pending_intents_symbol_source
            ON pending_intents(symbol, source_candle_timestamp)
            """
        )

        connection.commit()

    finally:
        connection.close()


def save_risk_state(
    *,
    equity_peak: float,
    day_start_equity: float,
    realized_daily_pnl: float,
    concurrent_positions: int,
    current_day: str | None,
    halted: bool,
    halt_reason: str | None,
    last_known_equity: float | None = None,
) -> None:
    connection = get_connection()

    try:
        connection.execute(
            """
            INSERT INTO risk_state (
                id,
                equity_peak,
                day_start_equity,
                realized_daily_pnl,
                concurrent_positions,
                current_day,
                halted,
                halt_reason,
                last_known_equity
            )
            VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                equity_peak = excluded.equity_peak,
                day_start_equity = excluded.day_start_equity,
                realized_daily_pnl = excluded.realized_daily_pnl,
                concurrent_positions = excluded.concurrent_positions,
                current_day = excluded.current_day,
                halted = excluded.halted,
                halt_reason = excluded.halt_reason,
                last_known_equity = excluded.last_known_equity
            """,
            (
                equity_peak,
                day_start_equity,
                realized_daily_pnl,
                concurrent_positions,
                current_day,
                int(halted),
                halt_reason,
                last_known_equity,
            ),
        )

        connection.commit()

    finally:
        connection.close()


def load_risk_state() -> dict | None:
    connection = get_connection()

    try:
        row = connection.execute(
            """
            SELECT
                equity_peak,
                day_start_equity,
                realized_daily_pnl,
                concurrent_positions,
                current_day,
                halted,
                halt_reason,
                last_known_equity
            FROM risk_state
            WHERE id = 1
            """
        ).fetchone()

        if row is None:
            return None

        raw_halted = row["halted"]

        if not (
            isinstance(raw_halted, bool)
            or (isinstance(raw_halted, int) and raw_halted in (0, 1))
        ):
            raise ValueError(
                f"persisted risk halted flag must be 0 or 1, got {raw_halted!r}"
            )

        if row["halt_reason"] is not None and not isinstance(
            row["halt_reason"], str
        ):
            raise ValueError(
                "persisted risk halt_reason must be a string or None"
            )

        return {
            "equity_peak": row["equity_peak"],
            "day_start_equity": row["day_start_equity"],
            "realized_daily_pnl": row["realized_daily_pnl"],
            "concurrent_positions": row["concurrent_positions"],
            "current_day": row["current_day"],
            "halted": bool(raw_halted),
            "halt_reason": row["halt_reason"],
            "last_known_equity": row["last_known_equity"],
        }

    finally:
        connection.close()


def save_intent(
    *,
    intent_id: str,
    symbol: str,
    side: str,
    decision_timestamp: str,
    source_candle_timestamp: str,
    status: str,
    atr: float | None,
    created_at: str,
    executed_at: str | None = None,
    trade_id: str | None = None,
    reason: str | None = None,
) -> None:
    """Persist an execution intent row.

    Raises DuplicateIntentError (a sqlite3.IntegrityError) on a duplicate
    intent_id or a duplicate (symbol, source_candle_timestamp).
    """
    connection = get_connection()

    try:
        connection.execute(
            """
            INSERT INTO pending_intents (
                intent_id,
                symbol,
                side,
                decision_timestamp,
                source_candle_timestamp,
                status,
                atr,
                created_at,
                executed_at,
                trade_id,
                reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                intent_id,
                symbol,
                side,
                decision_timestamp,
                source_candle_timestamp,
                status,
                atr,
                created_at,
                executed_at,
                trade_id,
                reason,
            ),
        )

        connection.commit()

    except sqlite3.IntegrityError as exc:
        raise DuplicateIntentError(
            f"intent not saved (duplicate intent_id or duplicate "
            f"(symbol, source_candle_timestamp)): {exc}"
        ) from exc

    finally:
        connection.close()


def load_pending_intents(status: str | None = None) -> list[dict]:
    """Load persisted intent rows. If `status` is provided, filter by it."""
    connection = get_connection()

    try:
        if status is None:
            rows = connection.execute(
                "SELECT * FROM pending_intents "
                "ORDER BY source_candle_timestamp ASC, created_at ASC"
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT * FROM pending_intents WHERE status = ? "
                "ORDER BY source_candle_timestamp ASC, created_at ASC",
                (status,),
            ).fetchall()

        return [dict(row) for row in rows]

    finally:
        connection.close()


def get_intent_row(intent_id: str) -> dict | None:
    connection = get_connection()

    try:
        row = connection.execute(
            "SELECT * FROM pending_intents WHERE intent_id = ?",
            (intent_id,),
        ).fetchone()

        return None if row is None else dict(row)

    finally:
        connection.close()


def transition_intent_status(
    *,
    intent_id: str,
    expected_status: str,
    new_status: str,
    updated_at: str,
    executing_at: str | None = None,
    executed_at: str | None = None,
    trade_id: str | None = None,
    closed_trade_id: str | None = None,
    reason: str | None = None,
) -> bool:
    """
    Atomic compare-and-set status transition.

    The row changes only if it is still in `expected_status`; returns
    True when exactly one row was updated, False when another actor (or
    an earlier call) already moved it. Optional fields that are None are
    left untouched, so a transition never erases existing audit data.
    """
    connection = get_connection()

    try:
        cursor = connection.execute(
            """
            UPDATE pending_intents
            SET status = ?,
                updated_at = ?,
                executing_at = COALESCE(?, executing_at),
                executed_at = COALESCE(?, executed_at),
                trade_id = COALESCE(?, trade_id),
                closed_trade_id = COALESCE(?, closed_trade_id),
                reason = COALESCE(?, reason)
            WHERE intent_id = ? AND status = ?
            """,
            (
                new_status,
                updated_at,
                executing_at,
                executed_at,
                trade_id,
                closed_trade_id,
                reason,
                intent_id,
                expected_status,
            ),
        )

        connection.commit()

        return cursor.rowcount == 1

    finally:
        connection.close()


def delete_intent(intent_id: str) -> None:
    connection = get_connection()

    try:
        connection.execute(
            "DELETE FROM pending_intents WHERE intent_id = ?",
            (intent_id,),
        )

        connection.commit()

    finally:
        connection.close()


def update_position_entry_time(symbol: str, entry_time: str) -> None:
    """
    One-time startup migration helper: rewrite a legacy naive position
    entry_time to a UTC-aware ISO timestamp.
    """
    connection = get_connection()
    try:
        connection.execute(
            """
            UPDATE positions
            SET entry_time = ?
            WHERE symbol = ?
            """,
            (entry_time, symbol),
        )
        connection.commit()
    finally:
        connection.close()


def update_intent_timestamps(
    intent_id: str,
    *,
    decision_timestamp: str | None = None,
    source_candle_timestamp: str | None = None,
    executed_at: str | None = None,
    executing_at: str | None = None,
    updated_at: str | None = None,
) -> None:
    """
    One-time startup migration helper: rewrite legacy naive timestamps on a
    persisted intent row to UTC-aware ISO strings.
    """
    updates: list[str] = []
    params: list[str] = []

    for col, val in (
        ("decision_timestamp", decision_timestamp),
        ("source_candle_timestamp", source_candle_timestamp),
        ("executed_at", executed_at),
        ("executing_at", executing_at),
        ("updated_at", updated_at),
    ):
        if val is not None:
            updates.append(f"{col} = ?")
            params.append(val)

    if not updates:
        return

    params.append(intent_id)
    connection = get_connection()
    try:
        connection.execute(
            f"UPDATE pending_intents SET {', '.join(updates)} WHERE intent_id = ?",
            tuple(params),
        )
        connection.commit()
    finally:
        connection.close()
