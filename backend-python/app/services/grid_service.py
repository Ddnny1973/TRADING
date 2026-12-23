"""
Grid service
Orchestrates grid calculation, order execution on Binance, and local persistence
"""

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from typing import Any, Dict, List, Optional

from app.config_auto_params import (
    GRID_LEVERAGE_DEFAULT,
    CHECK_CLOSE_GRACE_MINUTES,
    REPLENISH_POSITION_TOLERANCE_RATIO,
    MAX_NET_POSITION_RATIO,
    MAX_POSITION_HARD_MULTIPLE,
    OUT_OF_RANGE_POLICY,
    MAX_RECENTERS_PER_GRID,
    OUT_OF_RANGE_ATR_BUFFER,
    OUT_OF_RANGE_STRIKES_TO_TRIGGER,
    MAX_DAILY_DRAWDOWN_PCT,
    ER_LOOKBACK,
    REGIME_FILTER_MODE,
    REGIME_FILTER_ER_THRESHOLD,
    REGIME_FILTER_STRIKES_TO_ALERT,
    capped_balance,
)
from app.core.config import settings
from app.database.connection import get_sqlite_connection, SessionLocal, postgres_engine
from app.database.models import HistoricalGridLog, GridCycle, PnlSnapshot
from app.services.binance_client import BinanceClient
from app.services.grid_engine import GridEngine, GridType
from app.services.indicators import (
    calculate_atr,
    calculate_efficiency_ratio,
    calculate_grid_bounds,
    calculate_grid_pnl,
    check_sl_tp,
    validate_grid_step,
)

logger = logging.getLogger(__name__)

_BATCH_SIZE = 5
_INTER_BATCH_DELAY_SECONDS = 0.5

# Cierre de posición: código de Binance para "ReduceOnly Order is rejected" y
# relecturas de la posición mientras el exchange la actualiza.
_REDUCE_ONLY_REJECTED = -2022
_POSITION_SETTLE_READS = 4
_POSITION_SETTLE_DELAY_SECONDS = 1.0
_TERMINAL_ORDER_STATUSES = {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}
_MAX_REFRESH_FAILURES = 6  # consecutive unreconciled refresh cycles before auto-cancel (~30 min at 5 min/cycle)


class GridService:
    """Coordinates GridEngine, BinanceClient and SQLite persistence"""

    def __init__(self):
        self.binance = BinanceClient()
        # Consecutive refresh cycles (n8n polls every 5 min) where Binance
        # state could not be fully reconciled for a grid — either the whole
        # openOrders call failed, or an individual order could be confirmed
        # neither open nor closed. Resets to 0 on any clean refresh.
        # _MAX_REFRESH_FAILURES=6 -> auto-cancel window is ~30 minutes.
        self._refresh_fail_counters: Dict[str, int] = {}
        # T16: per-grid asyncio.Lock so two overlapping WF2 cycles (cron +
        # on-demand /monitorear) don't run refresh+replenish concurrently on
        # the same grid. Effectively serializes refresh_order_status() +
        # replenish_filled_orders() per grid via get_refresh_lock().
        self._refresh_locks: Dict[str, asyncio.Lock] = {}

    def get_refresh_lock(self, grid_id: str) -> asyncio.Lock:
        """
        Return the per-grid asyncio.Lock used to serialize the refresh +
        replenish critical section for a given grid. Different grids get
        different locks, so they never block each other. Bounded growth: a
        few grids/day at most, cleaned on cancel_grid().
        """
        lock = self._refresh_locks.get(grid_id)
        if lock is None:
            lock = asyncio.Lock()
            self._refresh_locks[grid_id] = lock
        return lock

    @staticmethod
    def _snap_down(value: Decimal, step: Decimal) -> Decimal:
        """Floor value to the nearest multiple of step (Binance tickSize/stepSize)"""
        if step <= 0:
            return value
        return (value / step).to_integral_value(rounding=ROUND_DOWN) * step

    @staticmethod
    def _max_net_position_qty(grid: Dict[str, Any]) -> Decimal:
        """
        Soft cap on how much one-sided inventory a grid may hold, in base asset.

        Scales with the grid size (a 12-level grid can absorb more inventory
        than a 5-level one) with settings.MAX_NET_POSITION_LEVELS as the floor.
        Reaching it only pauses replenishment on the accumulating side; the
        money-denominated backstop is stop_loss.

        Returns:
            Cap in base-asset quantity, or Decimal(0) when it cannot be derived
            (no quantity_per_order stored), meaning "no inventory limit".
        """
        qty_per_order = Decimal(str(grid.get("quantity_per_order") or 0))
        if qty_per_order <= 0:
            return Decimal("0")
        levels = Decimal(str(grid.get("levels") or 0))
        by_levels = (levels * MAX_NET_POSITION_RATIO).to_integral_value(rounding=ROUND_CEILING)
        slots = max(Decimal(settings.MAX_NET_POSITION_LEVELS), by_levels)
        return slots * qty_per_order

    @staticmethod
    def _grid_age_hours(grid: Dict[str, Any]) -> Optional[float]:
        """
        Calculate how many hours have passed since the grid was created.

        Args:
            grid: Grid dict with created_at timestamp (SQLite format: YYYY-MM-DD HH:MM:SS UTC)

        Returns:
            Age in hours, or None if timestamp cannot be parsed
        """
        raw = grid.get("created_at")
        if not raw:
            return None
        try:
            # SQLite CURRENT_TIMESTAMP is UTC
            opened = datetime.strptime(str(raw), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
        return (datetime.now(timezone.utc) - opened).total_seconds() / 3600.0

    @staticmethod
    def _set_grid_column(grid_id: str, column: str, value) -> None:
        """Best-effort UPDATE of a single grid column (never raises)."""
        try:
            conn = get_sqlite_connection()
            try:
                cursor = conn.cursor()
                cursor.execute(f"UPDATE grids SET {column} = ? WHERE id = ?", (value, grid_id))
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            print(f"Warning: could not update grids.{column} for {grid_id}: {e}")

    @staticmethod
    def _calculate_max_duration_hours(klines_interval: str, atr_period: int) -> float:
        """
        Calculate max grid duration deterministically from klines_interval and atr_period.

        Rule: max_duration = 4x (klines_interval * atr_period)
        - klines_interval → hours
        - atr_period (e.g., 14) → number of candles, each interval-wide
        - Product → total hours in ATR calculation window
        - 4x → assume that after 4x the ATR window, market has evolved enough
          to warrant recalculation

        Examples:
          - "4h" + atr(14) → 56h window → 224h max_duration (~9 days)
          - "1h" + atr(14) → 14h window → 56h max_duration (~2.3 days)
          - "1d" + atr(14) → 14d window → 56d max_duration (~2 months)
        """
        interval_to_hours = {
            "1m": 1 / 60,
            "3m": 3 / 60,
            "5m": 5 / 60,
            "15m": 15 / 60,
            "30m": 30 / 60,
            "1h": 1,
            "2h": 2,
            "4h": 4,
            "6h": 6,
            "8h": 8,
            "12h": 12,
            "1d": 24,
            "3d": 24 * 3,
            "1w": 24 * 7,
        }
        interval_hours = interval_to_hours.get(klines_interval, 4.0)  # default 4h if unknown
        atr_window_hours = interval_hours * atr_period
        max_duration_hours = atr_window_hours * 4
        return max_duration_hours

    _VALID_GRID_MODES = {"NEUTRAL", "LONG", "SHORT"}

    async def create_grid(self, symbol: str, levels: int, grid_type: str, quantity_per_order: float,
                           lower_price: Optional[float] = None, upper_price: Optional[float] = None,
                           atr_period: int = 14, atr_multiplier: float = 2.0,
                           klines_interval: str = "4h",
                           stop_loss: Optional[float] = None,
                           take_profit: Optional[float] = None,
                           max_duration_hours: Optional[float] = None,
                           leverage: Optional[int] = None,
                           grid_mode: str = "NEUTRAL",
                           parent_grid_id: Optional[str] = None,
                           recenter_count: int = 0,
                           inherited_qty: Optional[Decimal] = None,
                           inherited_price: Optional[Decimal] = None) -> Dict[str, Any]:
        """
        Calculate grid levels, place LIMIT orders on Binance and persist the grid.

        Bounds can be supplied manually (lower_price + upper_price together) or
        left out entirely so they are derived deterministically from ATR
        (calculate_atr + calculate_grid_bounds). Mixing the two (only one of the
        two prices given) is rejected. This is what lets an external orchestrator
        create a grid by sending only {symbol, levels, grid_type, quantity_per_order}.

        max_duration_hours: If omitted, calculated automatically from
                           klines_interval and atr_period as 4x the ATR window.
                           Represents the maximum hours the grid should run before
                           reevaluation is recommended.

        grid_mode: NEUTRAL (default) requires the account to have no open
                   position on `symbol` before creating the grid, and blocks
                   replenishment while a position drifts away from zero —
                   guards against a grid unintentionally stacking on top of
                   directional exposure. LONG/SHORT skip that guard.

        Raises:
            ValueError: if prices/bounds are invalid, grid_mode is unknown,
                        a NEUTRAL grid is requested with an existing position,
                        or current price/klines cannot be fetched
        """
        grid_mode = grid_mode.upper()
        if grid_mode not in self._VALID_GRID_MODES:
            raise ValueError(f"grid_mode must be one of {sorted(self._VALID_GRID_MODES)}, got {grid_mode!r}")

        # T15: kill-switch bloquea la creación de grids (incluye re-centrados,
        # que re-crean vía create_grid). Reactivar exige disarm explícito.
        if self.get_kill_switch_state()["active"]:
            raise ValueError(
                "Kill-switch ENGAGED: trading pausado, no se pueden crear grids. "
                "Reanude con POST /api/v1/kill-switch {action: disarm}."
            )

        manual_bounds_given = lower_price is not None or upper_price is not None
        manual_bounds_complete = lower_price is not None and upper_price is not None
        if manual_bounds_given and not manual_bounds_complete:
            raise ValueError(
                "Provide lower_price and upper_price together, or omit both so "
                "they are calculated automatically from ATR"
            )

        # Fail fast (before any pricing/klines calls) if NEUTRAL mode would
        # stack on top of an existing position from outside this bot.
        # If a small residual position exists (from a previous grid), close it
        # automatically instead of failing — this is common after cancel_grid
        # leaves a tiny dust position due to rounding.
        if grid_mode == "NEUTRAL":
            position_amt = await self._read_position_amt(symbol)
            if position_amt is None:
                raise ValueError(f"Could not read position for {symbol} — grid not created")
            if position_amt != 0:
                if await self._close_position(symbol, position_amt, parent_grid_id):
                    logger.info(
                        f"Closed residual position {position_amt} {symbol} before creating NEUTRAL grid"
                    )
                    position_amt = await self._settled_position_amt(symbol)
                if position_amt != 0:
                    raise ValueError(
                        f"Cannot create NEUTRAL grid for {symbol}: existing position {position_amt} != 0 "
                        "after automatic close attempt. Close manually or use grid_mode=LONG/SHORT."
                    )

        price_data = await self.binance.get_mark_price(symbol)
        if not price_data or "price" not in price_data:
            raise ValueError(f"Could not fetch current price for {symbol}")
        current_price = Decimal(str(price_data["price"]))

        if not manual_bounds_complete:
            klines = await self.binance.get_klines(symbol, interval=klines_interval, limit=atr_period + 1)
            if not klines:
                raise ValueError(f"Could not fetch klines for {symbol} to compute ATR-based bounds")
            atr = calculate_atr(klines, period=atr_period)
            bounds = calculate_grid_bounds(current_price, atr, Decimal(str(atr_multiplier)))
            lower_price = float(bounds["lower_price"])
            upper_price = float(bounds["upper_price"])

        if lower_price >= upper_price:
            raise ValueError("lower_price must be less than upper_price")

        engine = GridEngine(symbol, lower_price, upper_price, levels, GridType(grid_type))
        price_levels = engine.calculate_grid_levels()

        filters = await self.binance.get_symbol_filters(symbol)
        if not filters:
            raise ValueError(f"Could not fetch exchange filters for {symbol}")

        quantized_qty = self._snap_down(Decimal(str(quantity_per_order)), filters["step_size"])
        if quantized_qty <= 0:
            raise ValueError("quantity_per_order is smaller than the minimum step size for this symbol")

        min_notional_price = min(price_levels)
        if min_notional_price * quantized_qty < filters["min_notional"]:
            raise ValueError(
                f"quantity_per_order too small: order notional must be at least "
                f"{filters['min_notional']} (got {min_notional_price * quantized_qty})"
            )

        # Anti-duplicate guard (R-07): one RUNNING grid per symbol at a time
        # And global exposure limit (Paso 10): max concurrent grids
        conn_check = get_sqlite_connection()
        try:
            cursor_check = conn_check.cursor()
            cursor_check.execute(
                "SELECT id FROM grids WHERE symbol = ? AND status = 'RUNNING'", (symbol,)
            )
            existing = cursor_check.fetchone()
            if existing:
                raise ValueError(
                    f"A RUNNING grid for {symbol} already exists (id: {existing['id']}). "
                    "Cancel it before creating a new one."
                )

            # Check global exposure limit
            cursor_check.execute(
                "SELECT COUNT(*) AS c FROM grids WHERE status = 'RUNNING'"
            )
            count = cursor_check.fetchone()["c"]
            if count >= settings.MAX_CONCURRENT_GRIDS:
                raise ValueError(
                    f"Max concurrent grids ({settings.MAX_CONCURRENT_GRIDS}) reached. "
                    f"Cancel an existing grid before creating a new one."
                )
        finally:
            conn_check.close()

        # Validate account position mode and set leverage/margin before placing orders
        one_way = await self.binance.is_one_way_mode()
        if one_way is False:
            raise ValueError(
                "Account is in hedge (dual) mode — switch to one-way mode before running grids"
            )

        # Set leverage explicitly BEFORE placing any order (dynamic per grid)
        effective_leverage = leverage if leverage is not None else GRID_LEVERAGE_DEFAULT
        lev_result = await self.binance.set_leverage(symbol, effective_leverage)
        if lev_result is None:
            raise ValueError(f"Could not set leverage {effective_leverage}x for {symbol}")
        print(f"set_leverage({symbol}, {effective_leverage}) OK before placing orders: {lev_result}")

        if not await self.binance.ensure_symbol_settings(
            symbol,
            leverage=effective_leverage,
            margin_type=settings.DEFAULT_MARGIN_TYPE
        ):
            raise ValueError(f"Could not set leverage/margin type for {symbol}")

        # Validate grid step is large enough to cover fees and be profitable
        fees = await self.binance.get_commission_rate(symbol)
        maker_fee = fees["maker"] if fees else Decimal("0.0002")  # fallback: 0.02%
        validate_grid_step(
            Decimal(str(lower_price)),
            Decimal(str(upper_price)),
            levels,
            maker_fee,
            Decimal(str(settings.MIN_STEP_FEE_MULTIPLE))
        )

        # Build order specs for every grid level, keeping track of level_index
        order_specs = []
        for level_idx, level_price in enumerate(price_levels):
            quantized_price = self._snap_down(level_price, filters["tick_size"])
            side = "BUY" if quantized_price < current_price else "SELL"
            order_specs.append({
                "symbol": symbol,
                "side": side,
                "quantity": quantized_qty,
                "price": quantized_price,
                "level_index": level_idx,  # Track index for replenishment
            })

        # Place orders in batches of _BATCH_SIZE
        order_results: List[tuple] = []
        for batch_start in range(0, len(order_specs), _BATCH_SIZE):
            if batch_start > 0:
                await asyncio.sleep(_INTER_BATCH_DELAY_SECONDS)
            batch = order_specs[batch_start:batch_start + _BATCH_SIZE]
            results = await self.binance.place_batch_orders(batch)
            if results:
                order_results.extend(zip(batch, results))
            else:
                order_results.extend((spec, None) for spec in batch)

        # Calculate max_duration_hours if not provided (Opción A: rule-based)
        if max_duration_hours is None:
            max_duration_hours = self._calculate_max_duration_hours(klines_interval, atr_period)

        # Persist grid and all placed orders in a single DB transaction
        grid_id = str(uuid.uuid4())
        conn = get_sqlite_connection()
        try:
            cursor = conn.cursor()
            for column_def in (
                "leverage INTEGER DEFAULT 3",
                "quantity_per_order NUMERIC",
                "grid_mode TEXT DEFAULT 'NEUTRAL'",
                "inherited_qty TEXT",
                "inherited_price TEXT",
            ):
                try:
                    cursor.execute(f"ALTER TABLE grids ADD COLUMN {column_def}")
                except Exception:
                    pass  # column already exists
            cursor.execute(
                """INSERT INTO grids (id, symbol, lower_price, upper_price, levels, grid_type, status, stop_loss, take_profit, max_duration_hours, leverage, quantity_per_order, grid_mode, parent_grid_id, recenter_count, inherited_qty, inherited_price)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (grid_id, symbol, str(engine.lower_price), str(engine.upper_price), levels, grid_type, "RUNNING",
                 str(stop_loss) if stop_loss is not None else None,
                 str(take_profit) if take_profit is not None else None,
                 str(max_duration_hours) if max_duration_hours is not None else None,
                 effective_leverage, str(quantized_qty), grid_mode,
                 parent_grid_id, recenter_count,
                 str(inherited_qty) if inherited_qty else None,
                 str(inherited_price) if inherited_qty and inherited_price is not None else None)
            )
            orders_placed = 0
            for spec, order in order_results:
                if not order or "orderId" not in order:
                    print(f"Order skipped — Binance response: {order} | spec: price={spec['price']} side={spec['side']}")
                    continue
                cursor.execute(
                    """INSERT INTO grid_orders (id, grid_id, price, quantity, side, type, status, level_index, cycle)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (str(order["orderId"]), grid_id, str(spec["price"]), str(spec["quantity"]),
                     spec["side"], "LIMIT", "NEW", spec.get("level_index"), 0)
                )
                orders_placed += 1

            if orders_placed == 0:
                # Transaction is not committed — the grids INSERT above will be
                # rolled back automatically when conn.close() runs in the finally block.
                raise ValueError(
                    f"No orders were placed on Binance — all {len(order_results)} levels were rejected. "
                    "Common causes: insufficient margin (-2019, reduce quantity_per_order or add funds "
                    "to your Futures account), invalid price/quantity filters, or exchange connectivity issues. "
                    "Check container logs for the per-order Binance error codes."
                )

            conn.commit()
        finally:
            conn.close()

        return self.get_grid(grid_id)

    async def refresh_order_status(self, grid_id: str) -> Optional[Dict[str, Any]]:
        """
        Query Binance for the current status of every non-terminal order in
        a grid and update grid_orders in SQLite to match (NEW,
        PARTIALLY_FILLED, FILLED, CANCELED, REJECTED, EXPIRED - Binance's
        own status values, stored as-is).

        Optimization (Paso 9): uses GET /fapi/v1/openOrders (1 call) to get
        all open orders, then only queries individual orders that have closed
        (not in the open set). Reduces N calls to 1 + (closed orders).

        Dead-order / reconciliation safety net: if this grid's state cannot
        be fully confirmed against Binance (the openOrders call itself fails,
        or an individual order comes back neither open nor resolvable) for
        _MAX_REFRESH_FAILURES consecutive cycles, the grid is reconstructed
        from Binance allOrders; if that also fails, it is auto-canceled
        rather than left silently drifting between local and remote state.
        The result carries `refresh_status` / `unconfirmed_order_ids` /
        `extra_order_ids` (not persisted columns — added to the in-memory
        dict) so the caller can alert on partial mismatches even when the
        grid isn't bad enough to auto-cancel yet.

        Returns:
            Updated grid (with orders) or None if grid_id does not exist.
        """
        grid = self.get_grid(grid_id)
        if not grid:
            return None

        open_orders = [o for o in grid["orders"] if o["status"] not in _TERMINAL_ORDER_STATUSES]
        if not open_orders:
            self._refresh_fail_counters.pop(grid_id, None)
            grid["refresh_status"] = "ok"
            return grid

        # Fetch all open orders on Binance for this symbol (1 call)
        binance_open = await self.binance.get_open_orders(grid["symbol"])
        if binance_open is None:
            return await self._handle_refresh_failure(
                grid_id, grid, reason="openOrders call failed (network/API error)"
            )

        # Build set of orderIds that are still open on Binance
        open_order_ids = set(str(o["orderId"]) for o in binance_open)
        unconfirmed_ids: List[str] = []
        external_cancellations: List[Dict[str, Any]] = []

        conn = get_sqlite_connection()
        try:
            cursor = conn.cursor()

            for order in open_orders:
                order_id_str = str(order["id"])

                if order_id_str in open_order_ids:
                    # Order is still open on Binance - find and update from the fetched list
                    for binance_order in binance_open:
                        if str(binance_order["orderId"]) == order_id_str:
                            new_status = binance_order["status"]
                            executed_qty = binance_order.get("executedQty", "0")
                            avg_price = binance_order.get("avgPrice", "0")
                            cursor.execute(
                                "UPDATE grid_orders SET status = ?, executed_qty = ?, avg_fill_price = ? WHERE id = ?",
                                (new_status, executed_qty, avg_price, order["id"])
                            )
                            break
                else:
                    # Order is not in open list - must have closed, query individually to know status
                    remote = await self.binance.get_order_status(grid["symbol"], int(order["id"]))
                    if not remote or "status" not in remote:
                        # Dead/orphaned order: neither open on Binance nor
                        # resolvable via direct lookup. Leave local status
                        # untouched but flag it — this is exactly the
                        # "phantom order" drift scenario.
                        unconfirmed_ids.append(order_id_str)
                        continue
                    new_status = remote["status"]
                    executed_qty = remote.get("executedQty", "0")
                    avg_price = remote.get("avgPrice", "0")

                    # Reconciliation succeeded (we got a confirmed answer) but
                    # the answer is "someone/something canceled this outside
                    # the bot" — worth telling the operator even though local
                    # state is about to become consistent again.
                    if new_status == "CANCELED" and order["status"] != "CANCELED":
                        logger.warning(
                            f"Grid {grid_id}: external cancellation detected for order "
                            f"{order['id']} (was {order['status']}, price={order.get('price')}, "
                            f"qty={order.get('quantity')}, executed={executed_qty})"
                        )
                        external_cancellations.append({
                            "order_id": order_id_str,
                            "price": str(order.get("price", "0")),
                            "quantity": str(order.get("quantity", "0")),
                            "executed_qty": str(executed_qty),
                            "status_was": order["status"],
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                        })

                    cursor.execute(
                        "UPDATE grid_orders SET status = ?, executed_qty = ?, avg_fill_price = ? WHERE id = ?",
                        (new_status, executed_qty, avg_price, order["id"])
                    )

            conn.commit()
        finally:
            conn.close()

        if unconfirmed_ids:
            failure_result = await self._handle_refresh_failure(
                grid_id, self.get_grid(grid_id),
                reason=f"{len(unconfirmed_ids)} order(s) unconfirmed on Binance",
                unconfirmed_ids=unconfirmed_ids,
            )
            if external_cancellations:
                failure_result["external_cancellations"] = external_cancellations
            return failure_result

        # Clean reconciliation this cycle
        self._refresh_fail_counters.pop(grid_id, None)
        result = self.get_grid(grid_id)
        result["refresh_status"] = "ok"
        if external_cancellations:
            result["external_cancellations"] = external_cancellations
        # Extra visibility: orders open on Binance but not tracked locally
        # (e.g. manual intervention on the exchange UI, or a replenish race).
        local_open_ids = {str(o["id"]) for o in result["orders"] if o["status"] not in _TERMINAL_ORDER_STATUSES}
        extra_ids = sorted(open_order_ids - local_open_ids)
        if extra_ids:
            result["extra_order_ids"] = extra_ids
            logger.warning(f"Grid {grid_id}: {len(extra_ids)} order(s) open on Binance but untracked locally: {extra_ids}")

        # Monitoring (docs/analisis-bot/): best-effort, never break the refresh
        # response if Postgres or a Binance call for fees/balance is unavailable.
        try:
            await self._record_completed_cycles(grid_id, result["symbol"])
        except Exception as e:
            logger.warning(f"Grid {grid_id}: could not record completed cycles: {e}")
        try:
            pnl = await self.get_grid_pnl(grid_id)
            await self._write_pnl_snapshot(grid_id, pnl, len(local_open_ids))
        except Exception as e:
            logger.warning(f"Grid {grid_id}: could not write pnl_snapshot: {e}")

        return result

    async def _record_completed_cycles(self, grid_id: str, symbol: str) -> int:
        """
        Detect BUY+SELL round-trips completed since the last refresh and log
        them to Postgres `grid_cycles` (best-effort, never raises).

        A cycle closes when a replenish order (created in
        replenish_filled_orders(), linked via source_order_id to the order
        that triggered it) itself reaches FILLED. At that point both legs of
        the round-trip are filled and the real net PnL (after fees) of that
        cycle is known.

        Returns:
            Number of cycles recorded (0 if none, Postgres unavailable, or
            SQLite has no candidates yet).
        """
        if SessionLocal is None:
            return 0

        conn = get_sqlite_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM grid_orders WHERE grid_id = ? AND status = 'FILLED' "
                "AND source_order_id IS NOT NULL AND (cycle_logged IS NULL OR cycle_logged = 0)",
                (grid_id,)
            )
            closing_orders = [dict(row) for row in cursor.fetchall()]
            if not closing_orders:
                return 0

            fees = await self.binance.get_commission_rate(symbol)
            fee_rate = fees["maker"] if fees else Decimal("0.0002")  # fallback: 0.02%

            recorded = 0
            for closing in closing_orders:
                cursor.execute("SELECT * FROM grid_orders WHERE id = ?", (closing["source_order_id"],))
                source_row = cursor.fetchone()
                if not source_row:
                    continue
                source = dict(source_row)
                if source["status"] != "FILLED":
                    continue  # source not actually filled yet (shouldn't happen, guard anyway)

                buy_order, sell_order = (source, closing) if source["side"] == "BUY" else (closing, source)
                buy_price = Decimal(str(buy_order.get("avg_fill_price") or buy_order["price"]))
                sell_price = Decimal(str(sell_order.get("avg_fill_price") or sell_order["price"]))
                quantity = min(
                    Decimal(str(buy_order["executed_qty"] or 0)),
                    Decimal(str(sell_order["executed_qty"] or 0)),
                )
                if quantity <= 0:
                    continue

                gross_pnl = quantity * (sell_price - buy_price)
                fee_paid = quantity * (buy_price + sell_price) * fee_rate
                net_pnl = gross_pnl - fee_paid

                session = SessionLocal()
                try:
                    session.add(GridCycle(
                        grid_id=grid_id,
                        symbol=symbol,
                        cycle_number=int(closing.get("cycle") or 0),
                        buy_order_id=str(buy_order["id"]),
                        sell_order_id=str(sell_order["id"]),
                        buy_price=buy_price,
                        sell_price=sell_price,
                        quantity=quantity,
                        fee_paid=fee_paid,
                        gross_pnl=gross_pnl,
                        net_pnl=net_pnl,
                    ))
                    session.commit()
                finally:
                    session.close()

                cursor.execute("UPDATE grid_orders SET cycle_logged = 1 WHERE id = ?", (closing["id"],))
                conn.commit()
                recorded += 1

            return recorded
        finally:
            conn.close()

    async def _write_pnl_snapshot(self, grid_id: str, pnl: Optional[Dict[str, Any]],
                                   open_orders_count: int = 0) -> None:
        """
        Best-effort write of a PnL/equity point-in-time reading to Postgres
        `pnl_snapshots`. Meant to be called once per refresh cycle (~every
        15 min, driven by Workflow 2) so the equity curve can be
        reconstructed later instead of only knowing the grid's final PnL at
        close (historical_grid_logs). Never raises.
        """
        if SessionLocal is None or not pnl:
            return

        account_balance = None
        try:
            balance_data = await self.binance.get_account_balance()
            if balance_data and "balances" in balance_data:
                for item in balance_data["balances"]:
                    if item.get("asset") == "USDT":
                        account_balance = Decimal(str(item.get("availableBalance", 0)))
                        break
        except Exception as e:
            logger.warning(f"Grid {grid_id}: could not fetch account balance for pnl_snapshot: {e}")

        session = SessionLocal()
        try:
            session.add(PnlSnapshot(
                grid_id=grid_id,
                symbol=pnl["symbol"],
                realized_pnl=pnl["realized_pnl"],
                unrealized_pnl=pnl["unrealized_pnl"],
                total_pnl=pnl["total_pnl"],
                account_balance=account_balance,
                open_orders_count=open_orders_count,
            ))
            session.commit()
        finally:
            session.close()

    async def _handle_refresh_failure(
        self, grid_id: str, grid: Dict[str, Any], reason: str,
        unconfirmed_ids: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """
        Bump the per-grid failure counter; auto-cancel once it reaches
        _MAX_REFRESH_FAILURES instead of letting local/remote state drift
        indefinitely. Never raises — cancellation failures are logged and
        the grid is still reported back with its (unreconciled) local state.

        Before auto-canceling, attempts state reconstruction from
        GET /fapi/v1/allOrders to recover from transient drift rather than
        assuming the worst case.
        """
        count = self._refresh_fail_counters.get(grid_id, 0) + 1
        self._refresh_fail_counters[grid_id] = count
        logger.warning(f"Grid {grid_id}: refresh failure {count}/{_MAX_REFRESH_FAILURES} ({reason})")

        if count < _MAX_REFRESH_FAILURES:
            grid["refresh_status"] = "unreconciled"
            grid["refresh_failure_count"] = count
            if unconfirmed_ids:
                grid["unconfirmed_order_ids"] = unconfirmed_ids
            return grid

        logger.critical(
            f"Grid {grid_id}: {count} consecutive unreconciled refresh cycles — "
            f"attempting state reconstruction before auto-cancel"
        )

        # Attempt state reconstruction from Binance allOrders before giving up
        reconstructed = await self._try_reconstruct_state(grid_id, grid, reason)
        if reconstructed is not None:
            self._refresh_fail_counters.pop(grid_id, None)
            reconstructed["refresh_status"] = "reconstructed"
            logger.info(f"Grid {grid_id}: state reconstructed successfully from allOrders")
            return reconstructed

        # Reconstruction failed — proceed with auto-cancel
        logger.critical(
            f"Grid {grid_id}: state reconstruction failed — auto-canceling"
        )
        self._refresh_fail_counters.pop(grid_id, None)
        try:
            closed = await self.cancel_grid(
                grid_id,
                trigger_condition="RECONCILIATION_FAILED",
                failure_reason=reason,
            )
            if closed:
                closed["refresh_status"] = "auto_canceled"
                return closed
        except Exception as e:
            logger.critical(f"Grid {grid_id}: auto-cancel after reconciliation failure ALSO failed: {e}")

        grid["refresh_status"] = "auto_cancel_failed"
        return grid

    async def _try_reconstruct_state(
        self, grid_id: str, grid: Dict[str, Any], reason: str
    ) -> Optional[Dict[str, Any]]:
        """
        Attempt to reconcile local state by fetching ALL orders (open + closed)
        from Binance via GET /fapi/v1/allOrders. If we can resolve the unconfirmed
        orders, the grid survives. Returns the updated grid on success, None on
        failure.
        """
        try:
            all_orders = await self.binance.get_all_orders(grid["symbol"])
            if all_orders is None:
                logger.warning(f"Grid {grid_id}: reconstruction failed — allOrders call returned None")
                return None

            # Build lookup: orderId -> Binance order
            remote_map = {str(o["orderId"]): o for o in all_orders}

            grid = self.get_grid(grid_id) if not grid.get("orders") else grid
            open_orders = [o for o in grid["orders"] if o["status"] not in _TERMINAL_ORDER_STATUSES]

            conn = get_sqlite_connection()
            resolved_count = 0
            unresolved_ids = []
            try:
                cursor = conn.cursor()
                for order in open_orders:
                    order_id_str = str(order["id"])
                    remote = remote_map.get(order_id_str)
                    if remote:
                        new_status = remote["status"]
                        executed_qty = remote.get("executedQty", "0")
                        avg_price = remote.get("avgPrice", "0")
                        cursor.execute(
                            "UPDATE grid_orders SET status = ?, executed_qty = ?, avg_fill_price = ? WHERE id = ?",
                            (new_status, executed_qty, avg_price, order["id"])
                        )
                        resolved_count += 1
                    else:
                        unresolved_ids.append(order_id_str)
                conn.commit()
            finally:
                conn.close()

            if unresolved_ids:
                logger.warning(
                    f"Grid {grid_id}: reconstruction partial — {resolved_count} resolved, "
                    f"{len(unresolved_ids)} still unresolved: {unresolved_ids}"
                )
                return None

            logger.info(f"Grid {grid_id}: reconstructed {resolved_count} orders from allOrders")
            return self.get_grid(grid_id)

        except Exception as e:
            logger.error(f"Grid {grid_id}: reconstruction exception: {e}")
            return None

    async def replenish_filled_orders(self, grid_id: str) -> Dict[str, Any]:
        """
        Reposición de órdenes: por cada orden FILLED (o con executed_qty > 0 y no replenida),
        coloca la orden opuesta en el nivel adyacente.

        FIX 1A: Claim atómico en SQLite — reclamar replenish ANTES de colocar orden.
        FIX 1B: clientOrderId determinístico para idempotencia en Binance.

        Rules:
        - BUY llenada en nivel i  → SELL en nivel i+1
        - SELL llenada en nivel i → BUY en nivel i-1
        - Si no hay nivel adyacente (fill en el borde), skip
        - Idempotente (dos capas): claim atómico en DB + clientOrderId determinístico

        Returns:
            Dict con el detalle de la reposición. Cuando la posición supera la
            tolerancia (modo NEUTRAL) y la reposición se pausa en la pata que
            acumula, el resultado lleva `replenish_status: "paused_position"`
            + `replenish_position_amt` / `replenish_tolerance`, para que el
            llamador (POST /refresh → WF2) pueda notificarlo y el dashboard lo
            registre.
        """
        grid = self.get_grid(grid_id)
        if not grid or grid["status"] != "RUNNING":
            return {
                "replenish_status": "skipped",
                "replenish_placed": 0,
                "replenish_paused": 0,
                "replenish_blocked_side": None,
                "replenish_position_amt": 0.0,
                "replenish_tolerance": 0.0,
                "replenish_reason": "grid not running or not found",
            }

        # NEUTRAL mode: a grid earns precisely by holding inventory between
        # legs, so replenishment is only throttled near the soft cap — and even
        # then only on the side that would add to the existing exposure. The
        # opposite leg (the one that unloads inventory) keeps being placed,
        # which is what lets the position come back to zero on its own.
        blocked_side: Optional[str] = None
        position_amt = Decimal("0")
        tolerance = Decimal("0")
        if (grid.get("grid_mode") or "NEUTRAL").upper() == "NEUTRAL":
            position = await self.binance.get_position(grid["symbol"])
            position_amt = Decimal(position["positionAmt"]) if position else Decimal("0")
            tolerance = self._max_net_position_qty(grid) * REPLENISH_POSITION_TOLERANCE_RATIO
            if tolerance > 0 and abs(position_amt) > tolerance:
                blocked_side = "BUY" if position_amt > 0 else "SELL"
                logger.warning(
                    f"Grid {grid_id} ({grid['symbol']}) NEUTRAL mode: position {position_amt} "
                    f"over tolerance {tolerance} — pausing {blocked_side} replenishment this cycle"
                )

        # Recalculate grid levels using stored params
        engine = GridEngine(
            grid["symbol"],
            float(grid["lower_price"]),
            float(grid["upper_price"]),
            int(grid["levels"]),
            GridType(grid.get("grid_type") or "GEOMETRIC")
        )
        price_levels = engine.calculate_grid_levels()

        filters = await self.binance.get_symbol_filters(grid["symbol"])
        if not filters:
            return {
                "replenish_status": "skipped",
                "replenish_placed": 0,
                "replenish_paused": 0,
                "replenish_blocked_side": blocked_side,
                "replenish_position_amt": float(position_amt),
                "replenish_tolerance": float(tolerance),
                "replenish_reason": "could not fetch symbol filters",
            }

        # Find candidates for replenishment (filled but not yet replenished)
        conn = get_sqlite_connection()
        placed = 0
        paused = 0
        try:
            cursor = conn.cursor()
            grid_orders = self.get_grid(grid_id)["orders"]

            for o in grid_orders:
                executed = Decimal(o.get("executed_qty") or 0)
                if executed <= 0:
                    continue  # Not filled
                if o.get("replenished"):
                    continue  # Already replenished (the atomic claim below is still authoritative)

                idx = o.get("level_index")
                if idx is None:
                    continue  # No level info, nothing to replenish against

                # Determine opposite order position
                if o["side"] == "BUY" and idx + 1 < len(price_levels):
                    new_idx, new_side = idx + 1, "SELL"
                elif o["side"] == "SELL" and idx - 1 >= 0:
                    new_idx, new_side = idx - 1, "BUY"
                else:
                    continue  # Fill at grid edge, no adjacent level

                # Side is resolved before claiming so a throttled leg stays
                # claimable and gets replenished once the position unwinds.
                if new_side == blocked_side:
                    paused += 1
                    continue

                # CAPA A: Claim atómico — reclamar derecho a reponer ANTES de colocar orden
                cursor.execute(
                    "UPDATE grid_orders SET replenished = 1 "
                    "WHERE id = ? AND replenished = 0",
                    (o["id"],)
                )
                conn.commit()

                if cursor.rowcount != 1:
                    continue  # Otro ciclo ya reclamó esta orden — skip

                new_price = self._snap_down(price_levels[new_idx], filters["tick_size"])

                # CAPA B: clientOrderId determinístico para idempotencia en Binance
                # Formato: g{grid_id:8}-l{level:05d}-r{source_order:8}
                grid_id_short = grid_id[:8] if len(grid_id) >= 8 else grid_id
                source_order_short = str(o["id"])[:8] if str(o["id"]) else "unknown"
                client_order_id = f"g{grid_id_short}-l{new_idx:05d}-r{source_order_short}"[:36]

                # Colocar orden individual (no en batch por simplicidad y claridad atómica)
                try:
                    order_result = await self.binance.place_batch_orders(
                        [{
                            "symbol": grid["symbol"],
                            "side": new_side,
                            "quantity": Decimal(str(o["quantity"])),
                            "price": new_price,
                        }],
                        client_order_ids_map={0: client_order_id}
                    )

                    if order_result and order_result[0] and "orderId" in order_result[0]:
                        # Éxito: insertar nueva orden en DB
                        # source_order_id enlaza esta orden de reposición con la
                        # orden que la originó (o) — se usa después en
                        # _record_completed_cycles() para saber cuándo un ciclo
                        # BUY+SELL se cerró completamente (ver docs/analisis-bot/).
                        order = order_result[0]
                        cursor.execute(
                            """INSERT INTO grid_orders
                               (id, grid_id, price, quantity, side, type, status, level_index, cycle, source_order_id)
                               VALUES (?, ?, ?, ?, ?, ?, 'NEW', ?, ?, ?)""",
                            (str(order["orderId"]), grid_id, str(new_price),
                             str(o["quantity"]), new_side, "LIMIT",
                             new_idx, int(o.get("cycle") or 0) + 1, str(o["id"]))
                        )
                        conn.commit()
                        placed += 1
                    else:
                        # Fallo en Binance: si es clientOrderId duplicado (benigno), marcar como ya replenida y loguear
                        # Si es error real, revertir el claim para reintentar
                        error_msg = str(order_result[0]) if (order_result and order_result[0]) else "No response"
                        if "duplicate" in error_msg.lower() or "already" in error_msg.lower():
                            print(f"Replenish ya colocada (clientOrderId duplicado): {client_order_id}")
                            # Flag ya está 1, no revertir — se considera éxito benigno
                            placed += 1
                        else:
                            # Error real: revertir claim para próximo intento
                            print(f"Replenish falló ({error_msg}), revertiendo claim para {o['id']}")
                            cursor.execute(
                                "UPDATE grid_orders SET replenished = 0 WHERE id = ?",
                                (o["id"],)
                            )
                            conn.commit()

                except Exception as e:
                    print(f"Exception en replenish para {o['id']}: {e}")
                    # Revertir claim para reintentar
                    cursor.execute(
                        "UPDATE grid_orders SET replenished = 0 WHERE id = ?",
                        (o["id"],)
                    )
                    conn.commit()

        finally:
            conn.close()

        if paused:
            logger.info(
                f"Grid {grid_id} ({grid['symbol']}): {placed} órdenes repuestas, "
                f"{paused} en pausa por acumulación ({blocked_side})"
            )
        return {
            "replenish_status": "paused_position" if blocked_side else "ok",
            "replenish_placed": placed,
            "replenish_paused": paused,
            "replenish_blocked_side": blocked_side,
            "replenish_position_amt": float(position_amt),
            "replenish_tolerance": float(tolerance),
        }

    async def _effective_fee_rate(self, symbol: str) -> Decimal:
        """
        Best-effort real maker commission rate for a symbol, to feed
        calculate_grid_pnl() (T5). Honors both the Binance response keys
        ("maker") and whatever shape tests/fixtures may supply.

        Returns:
            Decimal rate, falling back to the hardcoded 0.02% on any failure.
        """
        try:
            fees = await self.binance.get_commission_rate(symbol)
            if isinstance(fees, dict):
                for key in ("maker", "makerCommission"):
                    if fees.get(key) is not None:
                        return Decimal(str(fees[key]))
        except Exception as e:
            logger.warning(f"Could not fetch commission rate for {symbol}: {e}")
        return Decimal("0.0002")

    @staticmethod
    def _orders_for_pnl(grid: Dict[str, Any]) -> List[Dict[str, Any]]:
        """
        Orders that calculate_grid_pnl() must see for this grid (A1a).

        A re-centred grid inherits its parent's inventory without placing an
        order for it. Without a cost basis, the child books the sells that
        unwind that inventory as a fresh short and values it against the
        current price, so parent + child stop adding up. The inherited
        position enters as a synthetic fill at the re-centre mark price — the
        same price the parent's closing PnL was marked at, so the chain sums
        exactly (up to one maker fee on the inherited notional).
        """
        orders = list(grid.get("orders") or [])
        raw_qty = grid.get("inherited_qty")
        raw_price = grid.get("inherited_price")
        if not raw_qty or not raw_price:
            return orders
        qty = Decimal(str(raw_qty))
        if qty == 0:
            return orders
        price = Decimal(str(raw_price))
        orders.insert(0, {
            "side": "BUY" if qty > 0 else "SELL",
            "price": price,
            "quantity": abs(qty),
            "executed_qty": abs(qty),
            "avg_fill_price": price,
            "status": "FILLED",
        })
        return orders

    async def get_grid_pnl(self, grid_id: str, current_price: Optional[Decimal] = None) -> Optional[Dict[str, Any]]:
        """
        Fetch a grid's current orders + mark price and compute PnL via the
        pure calculate_grid_pnl(). Does not call refresh_order_status() -
        call that first if you need PnL based on up to date fill status.

        Args:
            current_price: Reuse an already-fetched mark price (e.g. from
                close_grid_if_triggered's OUT_OF_RANGE check) instead of
                hitting Binance again in the same evaluation cycle.

        Raises:
            ValueError: if current price cannot be fetched
        """
        grid = self.get_grid(grid_id)
        if not grid:
            return None

        if current_price is None:
            price_data = await self.binance.get_mark_price(grid["symbol"])
            if not price_data or "price" not in price_data:
                raise ValueError(f"Could not fetch current price for {grid['symbol']}")
            current_price = Decimal(str(price_data["price"]))

        pnl = calculate_grid_pnl(self._orders_for_pnl(grid), current_price,
                                 fee_rate=await self._effective_fee_rate(grid["symbol"]))
        return {
            "grid_id": grid_id,
            "symbol": grid["symbol"],
            "current_price": current_price,
            **pnl,
        }

    def list_grids(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        List grids, optionally filtered by status.

        Args:
            status: Filter by status (RUNNING, CANCELED, etc.). None = all grids.

        Returns:
            List of grid dicts ordered by creation date (newest first).
        """
        conn = get_sqlite_connection()
        try:
            cursor = conn.cursor()
            if status:
                cursor.execute("SELECT * FROM grids WHERE status = ? ORDER BY created_at DESC", (status,))
            else:
                cursor.execute("SELECT * FROM grids ORDER BY created_at DESC")
            return [dict(row) for row in cursor.fetchall()]
        finally:
            conn.close()

    # ==========================================
    # KILL-SWITCH (T15)
    # ==========================================

    def _get_system_state(self, key: str) -> Optional[str]:
        conn = get_sqlite_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM system_state WHERE key = ?", (key,))
            row = cursor.fetchone()
            return row["value"] if row else None
        finally:
            conn.close()

    def _set_system_state(self, key: str, value: str) -> None:
        conn = get_sqlite_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO system_state (key, value, updated_at) "
                "VALUES (?, ?, CURRENT_TIMESTAMP) "
                "ON CONFLICT(key) DO UPDATE SET "
                "value = excluded.value, updated_at = CURRENT_TIMESTAMP",
                (key, value),
            )
            conn.commit()
        finally:
            conn.close()

    def get_kill_switch_state(self) -> Dict[str, Any]:
        """Estado persistido del kill-switch (solo SQLite, sin Binance)."""
        active = self._get_system_state("kill_switch") == "1"
        return {
            "active": active,
            "reason": self._get_system_state("kill_switch_reason") if active else None,
            "triggered_at": self._get_system_state("kill_switch_triggered_at") if active else None,
        }

    async def _engage_and_close_all(self, reason: str) -> List[str]:
        """Marca el kill-switch activo y cancela todos los grids RUNNING."""
        closed: List[str] = []
        for grid in self.list_grids(status="RUNNING"):
            try:
                result = await self.cancel_grid(
                    grid["id"], trigger_condition="KILL_SWITCH", failure_reason=reason
                )
                if result:
                    closed.append(grid["id"])
            except Exception as e:
                logger.error(f"kill-switch: error cancelando grid {grid['id']}: {e}")
        return closed

    async def engage_kill_switch(self, reason: str = "MANUAL") -> Dict[str, Any]:
        """Engage: persiste el estado, cierra todos los grids RUNNING y reporta."""
        self._set_system_state("kill_switch", "1")
        self._set_system_state("kill_switch_reason", reason)
        self._set_system_state("kill_switch_triggered_at", datetime.now(timezone.utc).isoformat())
        closed = await self._engage_and_close_all(reason)
        logger.warning(f"Kill-switch ENGAGED (reason={reason}) — grids cerrados: {closed}")
        return {"active": True, "reason": reason, "closed_grids": closed}

    async def disarm_kill_switch(self) -> Dict[str, Any]:
        """Disarm: desbloquea la creación de grids. No reabre grids cerrados."""
        self._set_system_state("kill_switch", "0")
        self._set_system_state("kill_switch_reason", "")
        self._set_system_state("kill_switch_triggered_at", "")
        logger.warning("Kill-switch DISARMED")
        return {"active": False, "reason": None, "closed_grids": []}

    def _daily_closed_pnl_usdt(self) -> float:
        """PnL realizado hoy (UTC) sumando grid_closures del día actual."""
        conn = get_sqlite_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT COALESCE(SUM(CAST(total_pnl AS REAL)), 0) AS pnl "
                "FROM grid_closures WHERE date(closed_at) = date('now')"
            )
            row = cursor.fetchone()
            return float(row["pnl"] or 0) if row else 0.0
        except Exception as e:
            logger.error(f"_daily_closed_pnl_usdt error: {e}")
            return 0.0
        finally:
            conn.close()

    async def check_daily_drawdown(self) -> Optional[Dict[str, Any]]:
        """
        Guardia de drawdown diario (T15). Best-effort e idempotente: si el
        kill-switch ya está activo (o MAX_DAILY_DRAWDOWN_PCT <= 0) no hace nada.
        Compara el PnL agregado del día (cierres realizados en SQLite + PnL no
        realizado de los grids RUNNING) contra el porcentaje del balance USDT.
        Si se supera el umbral, ENGAGE automático que cierra todos los grids y
        bloquea la creación. Nunca lanza: los errores se loguean y se ignora.
        """
        if MAX_DAILY_DRAWDOWN_PCT <= 0 or self.get_kill_switch_state()["active"]:
            return None
        try:
            balance = 0.0
            balance_data = await self.binance.get_account_balance()
            if balance_data:
                for entry in (balance_data.get("balances") or []):
                    if entry.get("asset") == "USDT":
                        balance = float(entry.get("balance") or 0)
                        break
            # A2: el umbral sale del mismo capital con el que se dimensionan los grids
            balance = capped_balance(balance)

            daily_pnl = self._daily_closed_pnl_usdt()
            for grid in self.list_grids(status="RUNNING"):
                try:
                    pnl = await self.get_grid_pnl(grid["id"])
                    if pnl:
                        daily_pnl += float(pnl.get("total_pnl") or 0)
                except Exception as e:
                    logger.error(f"check_daily_drawdown: pnl del grid {grid['id']} no disponible: {e}")

            threshold_pnl = -float(MAX_DAILY_DRAWDOWN_PCT) * balance
            if balance > 0 and daily_pnl <= threshold_pnl:
                reason = f"DAILY_DRAWDOWN daily_pnl={daily_pnl:.2f} threshold={threshold_pnl:.2f} usdt"
                self._set_system_state("kill_switch", "1")
                self._set_system_state("kill_switch_reason", reason)
                self._set_system_state("kill_switch_triggered_at", datetime.now(timezone.utc).isoformat())
                closed = await self._engage_and_close_all(reason)
                logger.warning(f"Kill-switch auto-ENGAGED por drawdown diario: {reason}")
                return {
                    "active": True, "reason": reason, "auto": True,
                    "daily_pnl": daily_pnl, "balance": balance, "closed_grids": closed,
                }
        except Exception as e:
            logger.error(f"check_daily_drawdown error: {e}")
        return None

    def get_grid(self, grid_id: str) -> Optional[Dict[str, Any]]:
        """Get a single grid with its orders"""
        conn = get_sqlite_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM grids WHERE id = ?", (grid_id,))
            grid_row = cursor.fetchone()
            if not grid_row:
                return None

            cursor.execute("SELECT * FROM grid_orders WHERE grid_id = ? ORDER BY created_at", (grid_id,))
            orders = [dict(row) for row in cursor.fetchall()]

            grid = dict(grid_row)
            grid["orders"] = orders
            return grid
        finally:
            conn.close()

    async def recenter_grid(self, grid_id: str) -> Optional[Dict[str, Any]]:
        """
        T2 RECENTER: instead of liquidating a grid that the price has run away
        from, cancel the open orders, KEEP the inventory and rebuild the grid
        around the current price in LONG/SHORT mode so the accumulated position
        can be unwound on the next reversal rather than sold at the low.

        Pipeline:
        1. Cancel open orders for the symbol WITHOUT place_market_close (inventory kept).
        2. Determine inherited net position to pick grid_mode (LONG/SHORT/NEUTRAL).
        3. Recompute ATR bounds around current price.
        4. Create the new grid passing parent_grid_id + incremented recenter_count.
           create_grid's anti-duplicate guard sees the old grid as CANCELED, so
           the RUNNING-per-symbol index is free.
        5. Return info about the re-centering.

        Returns:
            dict with new_grid_id, old_grid_id, symbol, grid_mode, reason,
            recenter_count; or None if grid not found or policy is not RECENTER.
        """
        grid = self.get_grid(grid_id)
        if not grid:
            return None
        if grid["status"] != "RUNNING":
            return {"old_grid_id": grid_id, "triggered": None}

        recenter_count = int(grid.get("recenter_count") or 0)
        symbol = grid["symbol"]

        # A1a: mark the parent to market BEFORE touching anything. Its total_pnl
        # at the re-centre price is its final result; the child inherits the
        # inventory at that same price (cost basis), so the chain adds up.
        parent_pnl = None
        try:
            parent_pnl = await self.get_grid_pnl(grid_id)
        except ValueError:
            pass  # mark price unavailable: log the closure without PnL rather than abort
        recenter_price = parent_pnl["current_price"] if parent_pnl else None

        # 1) Cancel open orders, keep inventory (no market close).
        ok = await self._cancel_orders_verified(symbol, grid_id)
        if not ok:
            raise ValueError(f"Could not cancel open orders for {symbol} — récentrage aborted")

        # Leer la posición ANTES de tocar el estado: si Binance no responde, el
        # grid sigue RUNNING y WF2 lo reintenta en el próximo ciclo.
        position_amt = await self._read_position_amt(symbol)
        if position_amt is None:
            raise ValueError(f"Could not read position for {symbol} — récentrage aborted")

        # Mark old grid CANCELED + record RECENTERED closure (with parent link for the NEW grid).
        conn = get_sqlite_connection()
        try:
            cursor = conn.cursor()
            non_terminal = [o for o in grid["orders"] if o["status"] not in _TERMINAL_ORDER_STATUSES]
            for order in non_terminal:
                cursor.execute("UPDATE grid_orders SET status = 'CANCELED' WHERE id = ?", (order["id"],))
            cursor.execute("UPDATE grids SET status = 'CANCELED' WHERE id = ?", (grid_id,))
            conn.commit()
        finally:
            conn.close()

        # 2) Inherited inventory direction picks the new grid_mode.
        if position_amt > 0:
            mode = "LONG"
        elif position_amt < 0:
            mode = "SHORT"
        else:
            mode = "NEUTRAL"

        # 3+4) Recompute bounds and create the new grid around current price.
        try:
            new_grid = await self.create_grid(
                symbol=symbol,
                levels=grid["levels"],
                grid_type=grid.get("grid_type") or "PERCENTAGE",
                quantity_per_order=float(grid.get("quantity_per_order") or 0),
                stop_loss=float(grid["stop_loss"]) if grid.get("stop_loss") is not None else None,
                take_profit=float(grid["take_profit"]) if grid.get("take_profit") is not None else None,
                max_duration_hours=float(grid["max_duration_hours"]) if grid.get("max_duration_hours") is not None else None,
                leverage=int(grid["leverage"]) if grid.get("leverage") is not None else None,
                grid_mode=mode,
                parent_grid_id=grid_id,
                recenter_count=recenter_count + 1,
                inherited_qty=position_amt if recenter_price is not None else None,
                inherited_price=recenter_price,
            )
        except Exception as e:
            # El hijo no nació (paso bajo el piso de comisiones, kill-switch,
            # margen...) y el padre ya está CANCELED: sin esto el inventario queda
            # abierto sin que nadie lo vigile (ENA, 2026-12-05). Se devuelve el
            # padre a RUNNING y se cierra por la vía normal; si el cierre también
            # falla, sigue RUNNING y WF2 lo reintenta.
            logger.error(f"Grid {grid_id} ({symbol}): re-centrado fallido, se cierra la posición: {e}")
            self._set_grid_column(grid_id, "status", "RUNNING")
            self._log_bot_health_event(
                "RECENTER_FAILED", grid_id, symbol, "critical",
                f"Re-centrado fallido de {symbol} con posición {position_amt}: {e}",
                {"error": str(e), "position_amt": str(position_amt)},
            )
            closed_grid = await self.cancel_grid(
                grid_id, trigger_condition="RECENTER_FAILED", failure_reason=str(e))
            return {"old_grid_id": grid_id, "new_grid_id": None, "symbol": symbol,
                    "triggered": "RECENTER_FAILED", "reason": str(e), "grid": closed_grid}

        # 5) Record RECENTERED in grid_closures once the new grid exists, with
        # the parent's real marked PnL (it used to be a hard-coded "0", which
        # made the inventory loss/gain vanish from every aggregate).
        new_grid_id = new_grid["id"]
        total_pnl_str = str(parent_pnl.get("total_pnl", "0")) if parent_pnl else "0"
        try:
            conn = get_sqlite_connection()
            try:
                cursor = conn.cursor()
                cursor.execute(
                    """INSERT INTO grid_closures
                       (grid_id, symbol, trigger_condition, total_pnl, position_amt_at_close, parent_grid_id)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (grid_id, symbol, "RECENTERED", total_pnl_str, str(position_amt), new_grid_id)
                )
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            print(f"Warning: could not insert RECENTERED grid_closure for {grid_id}: {e}")

        # A1a: the parent is terminal — log it to historical_grid_logs so the
        # dashboard stops treating its last pnl_snapshot as live PnL forever.
        self._log_grid_closure(self.get_grid(grid_id), parent_pnl, "RECENTERED")

        return {
            "old_grid_id": grid_id,
            "new_grid_id": new_grid_id,
            "symbol": symbol,
            "grid_mode": mode,
            "recenter_count": recenter_count + 1,
            "triggered": "RECENTERED",
        }

    async def _cancel_orders_verified(self, symbol: str, grid_id: str) -> bool:
        """
        Cancela todas las órdenes del símbolo y COMPRUEBA que no quede ninguna.

        En el demo, DELETE /allOpenOrders respondió 200 dejando órdenes vivas
        (incidente HYPE, 2026-11-23); las que sobrevivan se cancelan por ID. Si
        aun así queda alguna se avisa con ZOMBIE_ORDERS, sin frenar el cierre de
        la posición, que es lo urgente. False solo si falla la cancelación masiva.
        """
        if not await self.binance.cancel_all_open_orders(symbol):
            return False
        survivors = await self.binance.get_open_orders(symbol)
        if survivors:
            for order in survivors:
                await self.binance.cancel_order(symbol, order["orderId"])
            survivors = await self.binance.get_open_orders(symbol)
        if survivors is None:
            logger.warning(f"{symbol}: no se pudo verificar la cancelación de órdenes")
        elif survivors:
            ids = [str(o["orderId"]) for o in survivors]
            message = f"{len(ids)} órdenes de {symbol} siguen vivas tras cancelar: {', '.join(ids)}"
            logger.critical(message)
            self._log_bot_health_event("ZOMBIE_ORDERS", grid_id, symbol, "critical",
                                       message, {"order_ids": ids})
        return True

    async def _read_position_amt(self, symbol: str) -> Optional[Decimal]:
        """positionAmt neto; None si Binance no respondió (distinto de 'sin posición')."""
        position = await self.binance.get_position(symbol)
        return Decimal(str(position.get("positionAmt", "0"))) if position else None

    async def _settled_position_amt(self, symbol: str) -> Optional[Decimal]:
        """
        Posición tras un cierre, releyendo mientras no sea 0: justo después de la
        orden, Binance puede devolver todavía la posición anterior.
        """
        amt = None
        for attempt in range(_POSITION_SETTLE_READS):
            if attempt:
                await asyncio.sleep(_POSITION_SETTLE_DELAY_SECONDS)
            amt = await self._read_position_amt(symbol)
            if amt == 0:
                break
        return amt

    async def _close_position(self, symbol: str, position_amt: Decimal, grid_id: str) -> bool:
        """
        Cierra la posición a mercado con reduceOnly. Solo si Binance lo RECHAZA
        con -2022 (la orden no se ejecutó) y la posición sigue abierta, repite
        sin reduceOnly por la cantidad exacta releída: es lo único que cerró el
        corto de HYPE el 2026-11-27. Ante un timeout u otro error no se usa el
        respaldo: la primera orden pudo ejecutarse y la segunda abriría una
        posición contraria.
        """
        if await self.binance.place_market_close(symbol, position_amt):
            return True
        error = self.binance.last_close_error or {}
        remaining = await self._settled_position_amt(symbol)
        if remaining == 0:
            return True
        same_side = remaining is not None and (remaining > 0) == (position_amt > 0)
        if error.get("code") == _REDUCE_ONLY_REJECTED and same_side:
            logger.warning(f"{symbol}: reduceOnly rechazado (-2022); cierre sin reduceOnly por {remaining}")
            if await self.binance.place_market_close(symbol, remaining, reduce_only=False):
                return True
            error = self.binance.last_close_error or {}
        self._log_bot_health_event(
            "CLOSE_FAILED", grid_id, symbol, "critical",
            f"No se pudo cerrar {remaining if remaining is not None else position_amt} {symbol}: "
            f"{error.get('code')} {error.get('msg')}",
            {"code": error.get("code"), "msg": error.get("msg"), "position_amt": str(remaining)},
        )
        return False

    async def cancel_grid(self, grid_id: str, trigger_condition: str = "MANUAL",
                         close_position: bool = True,
                         failure_reason: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """
        Cancel all open orders for a grid and close the net position.

        Step 1: Cancel ALL open orders on the symbol (atomic /fapi/v1/allOpenOrders)
        Step 2: Close the net position with MARKET + reduceOnly (no orphaned position)
        Step 3: Update SQLite to mark all orders and grid as CANCELED
        Step 4: Log closure in historical_grid_logs (Postgres) if available

        With rule R-07 (1 RUNNING grid per symbol), canceling by symbol is safe
        and simpler than canceling by orderId.

        Args:
            close_position: If True, place a MARKET order to reduce any open position to 0.
                          Set to False only for testing.

        Raises:
            ValueError: if cancel_all_open_orders or place_market_close fails
        """
        grid = self.get_grid(grid_id)
        if not grid:
            return None

        final_pnl = None
        try:
            final_pnl = await self.get_grid_pnl(grid_id)
        except ValueError:
            pass  # current price unavailable - log without PnL rather than failing the cancel

        # 1) Cancel ALL open orders on the symbol (LIMIT + PARTIALLY_FILLED)
        ok = await self._cancel_orders_verified(grid["symbol"], grid_id)
        if not ok:
            raise ValueError(
                f"Could not cancel open orders for {grid['symbol']} — grid NOT closed"
            )

        # 2) Close the net position with MARKET reduceOnly
        if close_position:
            position_amt = await self._read_position_amt(grid["symbol"])
            if position_amt is None:
                # Sin este dato el grid quedaría CANCELED con inventario sin dueño.
                raise ValueError(
                    f"Orders canceled but position of {grid['symbol']} could NOT be read — grid NOT closed"
                )
            if position_amt != 0:
                if not await self._close_position(grid["symbol"], position_amt, grid_id):
                    raise ValueError(
                        f"Orders canceled but position {position_amt} {grid['symbol']} "
                        "could NOT be closed — manual intervention required"
                    )

        # 3) Persist state change locally + FIX 3: log to grid_closures
        position_amt_at_close = None
        if close_position:
            settled = await self._settled_position_amt(grid["symbol"]) if position_amt != 0 else Decimal("0")
            position_amt_at_close = str(settled if settled is not None else 0)
            # T17: a residual position after closing is dangerous — today it is
            # only discovered when creating the *next* grid fails. Surface it
            # immediately: log CRITICAL + emit a bot_health_events entry.
            residual = Decimal(position_amt_at_close)
            if residual != 0:
                message = (
                    f"Posición residual {residual} {grid['symbol']} tras el cierre "
                    f"(grid {grid_id}, trigger={trigger_condition}) — requiere intervención manual"
                )
                logger.critical(message)
                self._log_bot_health_event(
                    event_type="RESIDUAL_POSITION",
                    grid_id=grid_id,
                    symbol=grid["symbol"],
                    severity="critical",
                    message=message,
                    details={
                        "position_amt": str(residual),
                        "trigger_condition": trigger_condition,
                    },
                )

        total_pnl_str = str(final_pnl.get("total_pnl", "0")) if final_pnl else "0"

        conn = get_sqlite_connection()
        try:
            cursor = conn.cursor()
            non_terminal = [o for o in grid["orders"] if o["status"] not in _TERMINAL_ORDER_STATUSES]
            for order in non_terminal:
                cursor.execute("UPDATE grid_orders SET status = 'CANCELED' WHERE id = ?", (order["id"],))
            cursor.execute("UPDATE grids SET status = 'CANCELED' WHERE id = ?", (grid_id,))

            # FIX 3: Insert closure audit log to grid_closures (never fails — best effort)
            try:
                cursor.execute(
                    """INSERT INTO grid_closures
                       (grid_id, symbol, trigger_condition, failure_reason,
                        total_pnl, position_amt_at_close)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (grid_id, grid["symbol"], trigger_condition, failure_reason,
                     total_pnl_str, position_amt_at_close)
                )
            except Exception as e:
                print(f"Warning: could not insert grid_closures for {grid_id}: {e}")

            conn.commit()
        finally:
            conn.close()

        # T16: grid is terminal — release its refresh lock if no coroutine is
        # inside the critical section (safe to discard; grid IDs are UUIDs).
        dormant_lock = self._refresh_locks.get(grid_id)
        if dormant_lock is not None and not dormant_lock.locked():
            self._refresh_locks.pop(grid_id, None)

        # 4) Log closure (PostgreSQL)
        closed_grid = self.get_grid(grid_id)
        self._log_grid_closure(closed_grid, final_pnl, trigger_condition)
        if final_pnl:
            closed_grid["total_pnl"] = round(float(final_pnl["total_pnl"]), 4)
        return closed_grid

    def _log_grid_closure(self, grid: Dict[str, Any], pnl: Optional[Dict[str, Any]],
                           trigger_condition: str) -> None:
        """
        Best-effort write to historical_grid_logs (Postgres). Never raises -
        a logging failure must not block a cancellation that already
        happened on Binance/SQLite.
        """
        if SessionLocal is None:
            print("Warning: PostgreSQL not available, skipping historical_grid_logs write")
            return

        opened_at_raw = grid.get("created_at")
        opened_at = None
        if isinstance(opened_at_raw, datetime):
            opened_at = opened_at_raw
        elif opened_at_raw:
            try:
                opened_at = datetime.strptime(str(opened_at_raw), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                opened_at = None

        total_pnl = pnl["total_pnl"] if pnl else Decimal("0")

        session = SessionLocal()
        try:
            existing = session.query(HistoricalGridLog).filter_by(grid_id=grid["id"]).first()
            if existing:
                # Grid was already logged (e.g. cancelled twice) - update in place
                existing.closed_at = datetime.utcnow()
                existing.trigger_condition = trigger_condition
                existing.total_pnl = total_pnl
            else:
                log_entry = HistoricalGridLog(
                    grid_id=grid["id"],
                    symbol=grid["symbol"],
                    total_pnl=total_pnl,
                    trigger_condition=trigger_condition,
                    opened_at=opened_at,
                    closed_at=datetime.utcnow(),
                )
                session.add(log_entry)
            session.commit()
        except Exception as e:
            print(f"Warning: could not write historical_grid_logs for grid {grid['id']}: {e}")
            session.rollback()
        finally:
            session.close()

    def _log_bot_health_event(self, event_type: str, grid_id: str, symbol: str,
                              severity: str = "warning", message: str = "",
                              details: Optional[Dict[str, Any]] = None) -> None:
        """
        Best-effort write to bot_health_events (Postgres, T8). Never raises —
        monitoring must not block a cancel/recentering that already happened.
        """
        if postgres_engine is None:
            print("Warning: PostgreSQL not available, skipping bot_health_events write")
            return
        try:
            from sqlalchemy import text
            from psycopg2.extras import Json
            with postgres_engine.connect() as conn:
                conn.execute(
                    text(
                        "INSERT INTO bot_health_events "
                        "(event_type, grid_id, symbol, severity, message, details) "
                        "VALUES (:event_type, :grid_id, :symbol, :severity, :message, :details)"
                    ),
                    {
                        "event_type": event_type,
                        "grid_id": grid_id,
                        "symbol": symbol,
                        "severity": severity,
                        "message": message,
                        "details": Json(details) if details else None,
                    },
                )
                conn.commit()
        except Exception as e:
            print(f"Warning: could not write bot_health_events for {grid_id}: {e}")

    async def evaluate_regime_filter(self, grid_id: str) -> Optional[Dict[str, Any]]:
        """
        T20 filtro de régimen continuo (paso 1, MODE="OBSERVE").

        El ER se calculaba solo al lanzar (derive_interval en /auto-params);
        aquí se reevalúa en cada ciclo de WF2. Si el mercado pasa a tendencia
        persistente (ER > REGIME_FILTER_ER_THRESHOLD durante
        REGIME_FILTER_STRIKES_TO_ALERT ciclos), un grid NEUTRAL deja de
        cosechar y acumula inventario de un solo lado.

        MODE OBSERVE: loguea el evento TREND_REGIME en bot_health_events y
        devuelve el estado para exponerlo en /refresh — NO toca el grid.
        (Decisión de producto abierta: qué hacer si nadie responde al aviso;
        ver 03-plan T20. Modos futuros: RECENTER / CLOSE reusando la política.)

        Columna de bloqueo: grids.er_trend_strikes (conteo consecutivo),
        grids.er_last (último ER). El aviso se emite por transición (el ciclo
        exacto que cruza el umbral) para no spamear mientras la tendencia
        sigue; al volver a plano el contador se reinicia.

        Returns:
            {"mode", "er", "trend", "strikes", "interval", "alerted",
             "threshold"} o None si el grid no existe / no RUNNING / dentro
             del período de gracia / fallo de datos.
        """
        grid = self.get_grid(grid_id)
        if not grid or grid["status"] != "RUNNING":
            return None

        age_hours = self._grid_age_hours(grid)
        if age_hours is None or age_hours * 60 < CHECK_CLOSE_GRACE_MINUTES:
            return None

        interval = grid.get("klines_interval") or "4h"
        try:
            klines = await self.binance.get_klines(
                grid["symbol"], interval=interval, limit=ER_LOOKBACK + 1
            )
        except Exception as e:
            logger.warning(f"Grid {grid_id}: could not fetch klines for regime filter: {e}")
            return None
        if not klines or len(klines) < 2:
            logger.warning(f"Grid {grid_id}: not enough klines for regime filter")
            return None

        try:
            er = calculate_efficiency_ratio(klines)
        except Exception as e:
            logger.warning(f"Grid {grid_id}: regime filter ER error: {e}")
            return None

        self._set_grid_column(grid_id, "er_last", float(er))

        trend = er > REGIME_FILTER_ER_THRESHOLD
        strikes = int(grid.get("er_trend_strikes") or 0)
        strikes = (strikes + 1) if trend else 0
        self._set_grid_column(grid_id, "er_trend_strikes", strikes)

        alerted = False
        if trend and strikes == REGIME_FILTER_STRIKES_TO_ALERT:
            alerted = True
            self._log_bot_health_event(
                event_type="TREND_REGIME",
                grid_id=grid_id,
                symbol=grid["symbol"],
                severity="warning",
                message=(
                    f"Régimen: tendencia persistente en {interval} "
                    f"(ER {float(er):.3f} > {float(REGIME_FILTER_ER_THRESHOLD):.2f}, "
                    f"{strikes} ciclos seguidos). Modo {REGIME_FILTER_MODE}: no se "
                    f"tocó el grid. Pendiente de decisión: qué accionar si nadie responde."
                ),
                details={
                    "er": float(er),
                    "threshold": float(REGIME_FILTER_ER_THRESHOLD),
                    "strikes": strikes,
                    "interval": interval,
                    "mode": REGIME_FILTER_MODE,
                },
            )

        return {
            "mode": REGIME_FILTER_MODE,
            "er": float(er),
            "trend": trend,
            "strikes": strikes,
            "interval": interval,
            "alerted": alerted,
            "threshold": float(REGIME_FILTER_ER_THRESHOLD),
        }

    async def close_grid_if_triggered(self, grid_id: str) -> Optional[Dict[str, Any]]:
        """
        Evaluate whether a grid should be closed based on five conditions:
        1. EXPIRED: grid age >= max_duration_hours
        2. OUT_OF_RANGE: mark price outside [lower_price, upper_price]
        3. MAX_POSITION: net position beyond the hard cap (runaway inventory);
           merely exceeding the soft cap pauses replenishment instead of closing
        4. STOP_LOSS: total PnL <= stop_loss threshold
        5. TAKE_PROFIT: total PnL >= take_profit threshold

        Does not call refresh_order_status() first - call that beforehand
        if the decision needs up to date fills.

        Returns:
            {"grid": <grid dict>, "triggered": "EXPIRED" | "OUT_OF_RANGE" | "MAX_POSITION" |
             "STOP_LOSS" | "TAKE_PROFIT" | None, "net_position_qty": float,
             "accumulation_paused": bool}
            or None if grid_id does not exist.
        """
        grid = self.get_grid(grid_id)
        if not grid:
            return None

        if grid["status"] != "RUNNING":
            return {"grid": grid, "triggered": None}

        # Check 1: Expiration (age vs max_duration_hours)
        max_duration = grid.get("max_duration_hours")
        if max_duration is not None:
            age = self._grid_age_hours(grid)
            if age is not None and age >= float(max_duration):
                closed_grid = await self.cancel_grid(grid_id, trigger_condition="EXPIRED")
                return {"grid": closed_grid, "triggered": "EXPIRED"}

        # Fetch mark price once and reuse it for OUT_OF_RANGE + SL/TP below,
        # instead of hitting Binance twice in the same evaluation cycle.
        current_price: Optional[Decimal] = None
        price_data = await self.binance.get_mark_price(grid["symbol"])
        if price_data and "price" in price_data:
            current_price = Decimal(str(price_data["price"]))

        # Check 2: Price left the grid's range entirely. A strong trend that
        # blows through the range stops earning from oscillation and just
        # accumulates one-sided exposure — MAX_POSITION (below) is the
        # position-based backstop for this, this is the price-based one.
        # Grace period: skip OUT_OF_RANGE until grid has had time to establish
        # orders and complete at least one cycle.
        #
        # T2: only fire once the price is decisively beyond the range (an ATR
        # buffer kills re-centering on noise) AND has stayed out for
        # OUT_OF_RANGE_STRIKES_TO_TRIGGER consecutive WF2 cycles (~10 min each).
        # When it fires, OUT_OF_RANGE_POLICY decides: CLOSE (historical) or
        # RECENTER (keep inventory, rebuild around current price).
        if current_price is not None:
            age_hours = self._grid_age_hours(grid)
            if age_hours is not None and age_hours * 60 >= CHECK_CLOSE_GRACE_MINUTES:
                lower_price = Decimal(str(grid["lower_price"]))
                upper_price = Decimal(str(grid["upper_price"]))

                # ATR buffer to require a decisive departure, not a touch.
                buffer = Decimal("0")
                try:
                    klines = await self.binance.get_klines(
                        grid["symbol"], interval=grid.get("klines_interval", "4h"),
                        limit=(int(grid.get("atr_period") or 14) + 1)
                    )
                    if klines:
                        atr = calculate_atr(klines, period=int(grid.get("atr_period") or 14))
                        buffer = atr * OUT_OF_RANGE_ATR_BUFFER
                except Exception as e:
                    logger.warning(f"Grid {grid_id}: could not compute ATR buffer for OUT_OF_RANGE: {e}")

                decisive_out = current_price < (lower_price - buffer) or current_price > (upper_price + buffer)

                strikes = int(grid.get("out_of_range_strikes") or 0)
                strikes = (strikes + 1) if decisive_out else 0
                self._set_grid_column(grid_id, "out_of_range_strikes", strikes)

                if decisive_out and strikes >= OUT_OF_RANGE_STRIKES_TO_TRIGGER:
                    if OUT_OF_RANGE_POLICY == "RECENTER":
                        # Keep inventory and rebuild around the current price.
                        recenter_result = await self.recenter_grid(grid_id)
                        if recenter_result and recenter_result.get("new_grid_id"):
                            new_grid = self.get_grid(recenter_result["new_grid_id"])
                            logger.warning(
                                f"Grid {grid_id} ({grid['symbol']}) RECENTERED: price {current_price} "
                                f"decisively outside [{lower_price - buffer}, {upper_price + buffer}] "
                                f"({strikes} strikes, ATR buffer {buffer:.4g}) → new grid "
                                f"{recenter_result['new_grid_id']} ({recenter_result['grid_mode']})"
                            )
                            return {"grid": new_grid, "triggered": "RECENTERED"}
                        if recenter_result and recenter_result.get("triggered") == "RECENTER_FAILED":
                            return {"grid": recenter_result["grid"], "triggered": "RECENTER_FAILED"}
                        # RECENTER failed partway — fall back to close to avoid a stranded grid.
                        closed_grid = await self.cancel_grid(grid_id, trigger_condition="OUT_OF_RANGE")
                        return {"grid": closed_grid, "triggered": "OUT_OF_RANGE"}

                    # Policy CLOSE (historical behaviour): liquidate at market.
                    closed_grid = await self.cancel_grid(grid_id, trigger_condition="OUT_OF_RANGE")
                    logger.warning(
                        f"Grid {grid_id} ({grid['symbol']}) closed: "
                        f"price {current_price} decisively outside [{lower_price - buffer}, {upper_price + buffer}] "
                        f"({strikes} strikes, age {age_hours:.1f}h > {CHECK_CLOSE_GRACE_MINUTES}m grace)"
                    )
                    return {"grid": closed_grid, "triggered": "OUT_OF_RANGE"}

        # Check 3: inventory backstop. Holding one-sided inventory is how a
        # grid works, so exceeding the soft cap only pauses replenishment on
        # the accumulating side (see replenish_filled_orders). Closing here is
        # reserved for a runaway position — the loss is capped by stop_loss.
        soft_cap = self._max_net_position_qty(grid)
        position_amt = Decimal("0")
        accumulation_paused = False
        if soft_cap > 0:
            position = await self.binance.get_position(grid["symbol"])
            position_amt = Decimal(position["positionAmt"]) if position else Decimal("0")
            hard_cap = soft_cap * MAX_POSITION_HARD_MULTIPLE
            if abs(position_amt) > hard_cap:
                logger.warning(
                    f"Grid {grid_id} ({grid['symbol']}) closed: net position {position_amt} "
                    f"exceeds hard cap {hard_cap} (soft cap {soft_cap})"
                )
                closed_grid = await self.cancel_grid(grid_id, trigger_condition="MAX_POSITION")
                return {"grid": closed_grid, "triggered": "MAX_POSITION",
                        "net_position_qty": float(position_amt), "accumulation_paused": True}
            accumulation_paused = (
                abs(position_amt) > soft_cap * REPLENISH_POSITION_TOLERANCE_RATIO
            )

        # Check 4 & 5: SL/TP
        pnl = await self.get_grid_pnl(grid_id, current_price=current_price)

        stop_loss = Decimal(str(grid["stop_loss"])) if grid.get("stop_loss") is not None else None
        take_profit = Decimal(str(grid["take_profit"])) if grid.get("take_profit") is not None else None

        trigger = check_sl_tp(pnl["total_pnl"], stop_loss, take_profit)
        if trigger is None:
            return {"grid": grid, "triggered": None,
                    "net_position_qty": float(position_amt),
                    "accumulation_paused": accumulation_paused}

        closed_grid = await self.cancel_grid(grid_id, trigger_condition=trigger)
        return {"grid": closed_grid, "triggered": trigger,
                "net_position_qty": float(position_amt),
                "accumulation_paused": accumulation_paused}