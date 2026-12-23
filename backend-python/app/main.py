"""
FastAPI Application - Grid Trading Hybrid Backend
Main entry point for the trading engine microservice
"""

from typing import List, Optional, Dict, Any
import json as _json
import logging
import time

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from contextlib import asynccontextmanager
from pydantic import BaseModel

# Import configuration and services
from app.core.config import settings
from app.database.connection import init_db, postgres_engine
from app.services.dashboard_data import build_dashboard_data, render_dashboard_html
from app.services.account_summary import build_income_summary, MAX_LOOKBACK_DAYS as MAX_INCOME_LOOKBACK_DAYS
from app.services.exposure import ExposureUnavailable, build_exposure
from app.schemas.grid_schema import GridRequest, GridResponse, GridDetailResponse, GridPnlResponse, GridCloseCheckResponse, MarketAnalysisResponse, AutoParamsResponse, AutoParamsParams
from app.auto_params import auto_derive_params
from app.config_auto_params import MAX_RISK_PCT, LEVELS_BOUNDS, LEVERAGE_BOUNDS, SYMBOL_CACHE_TTL_SECONDS, capped_balance
from app.pair_selector import pick_best_pair, _balance_bucket
from app.services.grid_service import GridService
from app.services.indicators import calculate_atr, calculate_grid_bounds, calculate_position_size
from decimal import Decimal, ROUND_UP


class GridRequestWithLeverage(GridRequest):
    """GridRequest + dynamic leverage derived by /auto-params"""
    leverage: Optional[int] = None


class AutoParamsParamsV2(AutoParamsParams):
    """AutoParamsParams + volatility-derived leverage + authoritative qty/bounds"""
    leverage: int
    quantity_per_order: float = 0.0
    lower_price: float = 0.0
    upper_price: float = 0.0
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None


class AutoParamsResponseV2(AutoParamsResponse):
    """AutoParamsResponse + automatic symbol selection metadata"""
    params: Optional[AutoParamsParamsV2] = None
    symbol_selection: dict = {}
    warnings: List[str] = []
    code_version: str = ""

# Configure logging (Paso 13)
logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL, "INFO"),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("grid_trading")

grid_service = GridService()

# Marcador de versión del código: visible en /health y /auto-params para
# verificar remotamente qué build está corriendo (sin acceso a logs)
CODE_VERSION = "v1.20.0-safe-close"

# Cache de respuestas completas de /auto-params: (balance_bucket, symbol) → (ts, result)
_auto_params_cache: dict = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Lifespan context manager for startup and shutdown events
    """
    # Startup
    logger.info("🚀 Starting Grid Trading Backend...")
    init_db()
    server_time = await grid_service.binance.time_sync.sync_time()
    if server_time:
        logger.info(f"✅ Time synced with Binance. Offset: {grid_service.binance.time_sync.time_offset}ms")
    else:
        logger.warning("⚠️  Could not sync time with Binance. Using local clock.")
    logger.info(f"Config: MAX_CONCURRENT_GRIDS={settings.MAX_CONCURRENT_GRIDS}, "
                f"DEFAULT_RISK_PCT={settings.DEFAULT_RISK_PCT}, "
                f"DEFAULT_LEVERAGE={settings.DEFAULT_LEVERAGE}, "
                f"BALANCE_CAP_USDT={settings.BALANCE_CAP_USDT}, MAX_RISK_PCT={settings.MAX_RISK_PCT}, "
                f"MIN_NOTIONAL_FROM_MAINNET={settings.MIN_NOTIONAL_FROM_MAINNET}")
    yield
    # Shutdown
    logger.info("🛑 Shutting down Grid Trading Backend...")
    await grid_service.binance.close_session()


app = FastAPI(
    title="Grid Trading Hybrid API",
    description="Backend microservice for autonomous grid trading execution",
    version="0.1.0",
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    lifespan=lifespan,
    servers=[{"url": "/", "description": "Current server"}]
)


# ==========================================
# HEALTH CHECK ENDPOINTS
# ==========================================

@app.get("/health", tags=["Health"])
async def health_check():
    """Health check endpoint for Docker container"""
    # Quick status check
    binance_ok = grid_service.binance.time_sync.time_offset is not None
    return {
        "status": "healthy",
        "service": "grid-trading-backend",
        "version": "0.1.0",
        "code_version": CODE_VERSION,
        "binance_synced": binance_ok,
        "time_offset_ms": grid_service.binance.time_sync.time_offset or "unknown",
        "kill_switch": grid_service.get_kill_switch_state()
    }


@app.get("/", tags=["Info"])
async def root():
    """Root endpoint with API information and system status"""
    running_grids = grid_service.list_grids(status="RUNNING")
    return {
        "service": "Grid Trading Hybrid - Backend",
        "status": "ready",
        "api_version": "v1",
        "code_version": CODE_VERSION,
        "docs": "/api/docs",
        "running_grids": len(running_grids),
        "max_concurrent_grids": settings.MAX_CONCURRENT_GRIDS,
        "balance_cap_usdt": settings.BALANCE_CAP_USDT,
        "max_risk_pct": settings.MAX_RISK_PCT,
        "default_risk_pct": settings.DEFAULT_RISK_PCT,
        "default_leverage": settings.DEFAULT_LEVERAGE,
    }


# ==========================================
# DASHBOARD (rendimiento del bot, lee postgres-trading)
# ==========================================

@app.get("/dashboard", response_class=HTMLResponse, include_in_schema=False, tags=["Dashboard"])
async def dashboard_page():
    """Dashboard HTML con la evolución del bot (datos en vivo de postgres-trading)."""
    if postgres_engine is None:
        raise HTTPException(status_code=503, detail="PostgreSQL no disponible")
    return render_dashboard_html(build_dashboard_data(postgres_engine))


@app.get("/api/v1/dashboard/data", tags=["Dashboard"])
async def dashboard_data():
    """JSON con el dataset del dashboard (equivalente a scripts/dashboard/export_data.py)."""
    if postgres_engine is None:
        raise HTTPException(status_code=503, detail="PostgreSQL no disponible")
    return build_dashboard_data(postgres_engine)


_INCOME_SUMMARY_TTL_SECONDS = 300
_income_summary_cache: Dict[int, Any] = {}


@app.get("/api/v1/account/income-summary", tags=["Dashboard"])
async def account_income_summary(days: int = 30):
    """
    A1b: resultado neto real desde Binance (/fapi/v1/income + /fapi/v2/account),
    independiente de la contabilidad interna del bot. net_trading = PnL
    realizado + comisiones + funding del período; net_with_open suma el PnL no
    realizado actual. Las transferencias se reportan aparte. days ≤ 90 (límite
    de Binance). Cache de 5 min por valor de days.
    """
    if days < 1 or days > MAX_INCOME_LOOKBACK_DAYS:
        raise HTTPException(status_code=422, detail=f"days debe estar entre 1 y {MAX_INCOME_LOOKBACK_DAYS}")
    cached = _income_summary_cache.get(days)
    if cached and time.time() - cached[0] < _INCOME_SUMMARY_TTL_SECONDS:
        return cached[1]
    summary = await build_income_summary(grid_service.binance, days)
    _income_summary_cache[days] = (time.time(), summary)
    return summary


@app.get("/api/v1/account/exposure", tags=["Monitoring"])
async def account_exposure():
    """
    Posiciones y órdenes abiertas reales en Binance, cruzadas con los grids
    RUNNING. `orphan=true` marca inventario u órdenes que ningún grid vigila.
    Solo lectura. Si Binance no responde devuelve 502, nunca una cuenta "limpia".
    """
    try:
        return await build_exposure(grid_service)
    except ExposureUnavailable as e:
        raise HTTPException(status_code=502, detail=str(e))


# ==========================================
# MARKET ANALYSIS ENDPOINTS (read-only)
# ==========================================

@app.get("/api/v1/market-analysis/{symbol}", response_model=MarketAnalysisResponse, tags=["Analysis"])
async def analyze_market(symbol: str, atr_period: int = 14, atr_multiplier: float = 2.0,
                        klines_interval: str = "4h", risk_pct: float = None, levels: int = None):
    """
    Analyze market conditions for a symbol without placing any orders.

    Returns current price, ATR, and suggested grid bounds. If risk_pct and levels
    are provided, also calculates suggested_quantity_per_order based on account balance.

    Args:
        symbol: Trading pair (e.g., BTCUSDT)
        atr_period: Number of True Range periods for ATR (default 14)
        atr_multiplier: ATR multiplier for grid width (default 2.0)
        klines_interval: Kline interval for ATR calculation (default "4h")
        risk_pct: Risk as fraction (0.01 = 1%). If provided with levels,
                 calculates quantity_per_order. Omit to skip.
        levels: Number of grid levels. Required if risk_pct is provided.

    Returns:
        MarketAnalysisResponse with current price, ATR, bounds,
        and optionally suggested_quantity_per_order.

    Raises:
        ValueError (400): if current price/klines cannot be fetched, or if
                         risk_pct provided without levels (or vice versa)
    """
    price_data = await grid_service.binance.get_mark_price(symbol)
    if not price_data or "price" not in price_data:
        raise ValueError(f"Could not fetch current price for {symbol}")
    current_price = Decimal(str(price_data["price"]))

    klines = await grid_service.binance.get_klines(symbol, interval=klines_interval, limit=atr_period + 1)
    if not klines:
        raise ValueError(f"Could not fetch klines for {symbol} to compute ATR")

    atr = calculate_atr(klines, period=atr_period)
    bounds = calculate_grid_bounds(current_price, atr, Decimal(str(atr_multiplier)))

    response = {
        "symbol": symbol,
        "current_price": float(current_price),
        "atr": float(atr),
        "atr_period": atr_period,
        "atr_multiplier": atr_multiplier,
        "klines_interval": klines_interval,
        "suggested_lower_price": float(bounds["lower_price"]),
        "suggested_upper_price": float(bounds["upper_price"]),
        "suggested_range": float(bounds["upper_price"] - bounds["lower_price"]),
    }

    # Calculate suggested quantity if levels provided (risk_pct has default)
    if levels is not None:
        effective_risk_pct = risk_pct if risk_pct is not None else settings.DEFAULT_RISK_PCT

        balance_data = await grid_service.binance.get_account_balance()
        if not balance_data or "balances" not in balance_data:
            raise ValueError(f"Could not fetch account balance for {symbol}")

        # Find USDT balance
        usdt_balance = None
        for balance_item in balance_data["balances"]:
            if balance_item.get("asset") == "USDT":
                usdt_balance = Decimal(str(balance_item.get("availableBalance", 0)))
                break

        if usdt_balance is None or usdt_balance <= 0:
            raise ValueError("No available USDT balance in account")

        # Calculate allocated capital and suggested SL
        capital_asignado = usdt_balance * Decimal(str(effective_risk_pct))
        suggested_sl = capital_asignado * Decimal("0.5")  # SL at 50% of allocated capital

        quantity = calculate_position_size(
            usdt_balance,
            Decimal(str(effective_risk_pct)),
            levels,
            Decimal(str(bounds["lower_price"])),
            Decimal(str(bounds["upper_price"]))
        )
        response["suggested_quantity_per_order"] = float(quantity)
        response["allocated_capital"] = float(capital_asignado)
        response["suggested_stop_loss"] = float(suggested_sl)

        # Viability check against exchange minimums (min_notional + step_size).
        # Deterministic and transparent: the endpoint never inflates the
        # suggested quantity; it reports the minimum viable one so the
        # orchestrator (WF1) can decide/notify explicitly.
        filters = await grid_service.binance.get_symbol_filters(symbol)
        # Fallback to known Binance Futures minimums if exchange info unavailable.
        min_notional = filters["min_notional"] if filters else Decimal("50")
        step = filters["step_size"] if filters else Decimal("0.001")

        lower_bound = Decimal(str(bounds["lower_price"]))
        upper_bound = Decimal(str(bounds["upper_price"]))
        # Smallest step-multiple whose notional at the lowest grid level
        # still clears min_notional (worst case = lower bound).
        steps_needed = (min_notional / lower_bound / step).to_integral_value(rounding=ROUND_UP)
        min_viable_qty = max(steps_needed * step, step)
        avg_price = (lower_bound + upper_bound) / 2
        required_risk_pct = (min_viable_qty * Decimal(levels) * avg_price) / usdt_balance
        response["min_viable_quantity"] = float(min_viable_qty)
        response["grid_viable"] = quantity >= min_viable_qty
        response["required_risk_pct"] = float(required_risk_pct)

    return response


# ==========================================
# GRID TRADING ENDPOINTS
# ==========================================

@app.post("/api/v1/grids", response_model=GridDetailResponse, tags=["Grids"])
async def create_grid(request: GridRequestWithLeverage):
    """
    Calculate grid levels, place orders on Binance and persist the grid.

    Omit lower_price and upper_price together to have them calculated
    automatically from ATR (atr_period / atr_multiplier / klines_interval).
    """
    grid = await grid_service.create_grid(
        leverage=request.leverage,
        symbol=request.symbol,
        levels=request.levels,
        grid_type=request.grid_type,
        quantity_per_order=request.quantity_per_order,
        lower_price=request.lower_price,
        upper_price=request.upper_price,
        atr_period=request.atr_period,
        atr_multiplier=request.atr_multiplier,
        klines_interval=request.klines_interval,
        stop_loss=request.stop_loss,
        take_profit=request.take_profit,
        max_duration_hours=request.max_duration_hours,
        grid_mode=request.grid_mode,
    )
    return grid


@app.get("/api/v1/grids", response_model=List[GridResponse], tags=["Grids"])
async def list_grids(status: str = None):
    """
    List all grids, optionally filtered by status.

    Query params:
        status (optional): Filter by status — RUNNING, CANCELED, etc.
                          Omit to list all grids regardless of status.

    Returns:
        List of GridResponse (grid info without orders).
    """
    return grid_service.list_grids(status=status)


@app.get("/api/v1/grids/{grid_id}", response_model=GridDetailResponse, tags=["Grids"])
async def get_grid(grid_id: str):
    """Get grid details including its orders"""
    grid = grid_service.get_grid(grid_id)
    if not grid:
        raise HTTPException(status_code=404, detail="Grid not found")
    return grid


@app.delete("/api/v1/grids/{grid_id}", response_model=GridDetailResponse, tags=["Grids"])
async def cancel_grid(grid_id: str):
    """Cancel all open orders for a grid and stop it"""
    grid = await grid_service.cancel_grid(grid_id)
    if not grid:
        raise HTTPException(status_code=404, detail="Grid not found")
    return grid


@app.post("/api/v1/grids/{grid_id}/recenter", response_model=GridDetailResponse, tags=["Grids"])
async def recenter_grid(grid_id: str):
    """
    T2 RECENTER — re-centrar un grid cuyo precio se escapó del rango: cancela
    las órdenes abiertas, conserva el inventario y reconstruye el grid alrededor
    del precio actual en modo LONG/SHORT (según el inventario heredado) en vez
    de liquidarlo a mercado. Pensado para WF1/WF2 / uso manual.
    """
    result = await grid_service.recenter_grid(grid_id)
    if not result:
        raise HTTPException(status_code=404, detail="Grid not found")
    if result.get("triggered") == "RECENTERED":
        return grid_service.get_grid(result["new_grid_id"])
    if result.get("triggered") == "RECENTER_FAILED":
        raise HTTPException(status_code=409, detail=f"Re-centrado fallido; el grid se cerró: {result['reason']}")
    raise HTTPException(status_code=400, detail="Grid is not RUNNING")


@app.post("/api/v1/grids/{grid_id}/refresh", response_model=GridDetailResponse, tags=["Grids"])
async def refresh_grid_orders(grid_id: str):
    """
    Refresh grid order status from Binance and replenish filled orders.

    Steps:
    1. Sync order status with Binance (fills, cancellations, etc.)
    2. Replenish filled orders: for each FILLED order, place the opposite
       order at the adjacent grid level (if available)

    Intended to be called periodically by the external orchestrator
    (Workflow 2 every 15 min). Handles Fase 3 grid cycling.
    """
    # T15: guardia de drawdown diario al inicio de cada ciclo de refresh.
    # Si el PnL agregado del día cruza el umbral, ENGAGE automático que cierra
    # todos los grids y bloquea la creación — el siguiente ciclo no actualiza.
    await grid_service.check_daily_drawdown()

    # T16: serialize refresh+replenish per grid so overlapping WF2 cycles
    # (cron + on-demand /monitorear) never run concurrently on the same grid.
    async with grid_service.get_refresh_lock(grid_id):
        grid = await grid_service.refresh_order_status(grid_id)
        if not grid:
            raise HTTPException(status_code=404, detail="Grid not found")

        # Replenish filled orders to create continuous grid cycles
        replenish = await grid_service.replenish_filled_orders(grid_id)

        # T20 (paso 1, OBSERVE): régimen continuo. Reevalúa el ER del símbolo
        # en cada ciclo de WF2; si la tendencia persiste, loguea TREND_REGIME
        # y lo expone en la respuesta (sin tocar el grid). Best-effort: un
        # fallo del filtro nunca debe romper el refresh.
        try:
            regime = await grid_service.evaluate_regime_filter(grid_id)
        except Exception as e:
            logger.warning(f"Regime filter error for grid {grid_id}: {e}")
            regime = None

    if replenish.get("replenish_placed", 0) > 0:
        # get_grid() returns a fresh dict without the transient reconciliation
        # fields refresh_order_status() attached above — carry them over so
        # n8n still sees refresh_status/unconfirmed_order_ids on this call.
        reconciliation_fields = {
            k: grid.get(k) for k in
            ("refresh_status", "refresh_failure_count", "unconfirmed_order_ids",
             "extra_order_ids", "external_cancellations")
            if k in grid
        }
        grid = grid_service.get_grid(grid_id)
        grid.update(reconciliation_fields)

    # Surface the replenish state (paused_position / ok / skipped) on every
    # refresh, even when no new order was placed this cycle, so WF2 can notify
    # and the dashboard leaves a trace.
    grid.update(replenish)

    # T20: exponer el estado del filtro de régimen (ER del símbolo, tendencia,
    # conteo de ciclos en tendencia) para telemetría / notificación de WF2.
    if regime:
        grid["regime"] = regime

    return grid


@app.get("/api/v1/grids/{grid_id}/pnl", response_model=GridPnlResponse, tags=["Grids"])
async def get_grid_pnl(grid_id: str):
    """
    Compute realized/unrealized PnL for a grid from its current local order
    state. Call POST /api/v1/grids/{grid_id}/refresh first to make sure
    fills are up to date.
    """
    pnl = await grid_service.get_grid_pnl(grid_id)
    if not pnl:
        raise HTTPException(status_code=404, detail="Grid not found")
    return pnl


@app.post("/api/v1/grids/{grid_id}/check-close", response_model=GridCloseCheckResponse, tags=["Grids"])
async def check_close_grid(grid_id: str):
    """
    Compare current PnL against the grid's stop_loss/take_profit and cancel
    it automatically if triggered. Call POST .../refresh first if the
    decision needs up to date fills - this endpoint does not refresh on its
    own. Intended to be polled periodically by the external orchestrator,
    same as .../refresh (see roadmap Fase 3.3).
    """
    result = await grid_service.close_grid_if_triggered(grid_id)
    if not result:
        raise HTTPException(status_code=404, detail="Grid not found")
    return result


# ==========================================
# AUTO PARAMETER DERIVATION
# ==========================================

@app.get("/auto-params", response_model=AutoParamsResponseV2, tags=["Auto Derivation"])
async def get_auto_params(balance: float, symbol: Optional[str] = None):
    """
    Auto-derive grid parameters from balance (symbol optional).

    If symbol is omitted, the best pair is selected automatically by scoring
    the USDT-M perpetual universe (ER, volume, ATR%, funding) — see
    app/pair_selector.py. Pass symbol to override manually.

    Derivation process:
    1. Select pair (auto scoring or manual override)
    2. Fetch market data (klines, min_notional)
    3. Calculate ATR(14) and derive leverage from ATR%
    4. Select flattest interval (lowest Efficiency Ratio)
    5. Derive multiplier from real price range
    6. Derive levels based on fee coverage
    7. Derive risk_pct, reducing levels if needed to fit within MAX_RISK_PCT

    Example:
        GET /auto-params?balance=5200            (auto selection)
        GET /auto-params?balance=5200&symbol=BTCUSDT  (manual override)
    """
    if balance <= 0:
        raise HTTPException(status_code=422, detail="balance debe ser mayor a 0")
    if balance < 10:
        raise HTTPException(status_code=422, detail=f"balance mínimo es 10 USDT (recibido: {balance})")
    if balance > 1_000_000:
        raise HTTPException(status_code=422, detail=f"balance máximo es 1,000,000 USDT (recibido: {balance})")

    warnings = []
    # A2: el demo dimensiona como la cuenta real (min(balance, BALANCE_CAP_USDT))
    balance_cap = capped_balance(balance)
    if balance_cap < balance:
        warnings.append(f"Perfil microcapital (A2): balance {balance:g} limitado a {balance_cap:g} USDT")
        balance = balance_cap
    if balance < 500:
        warnings.append("Balance < 500 USDT: pares viables pueden ser limitados")

    # Full-response cache (same TTL/bucket as the pair selector) so repeated
    # Full-response cache only applies to manual symbol requests. Auto mode
    # must stay live: it needs to see which symbols currently have a RUNNING
    # grid so /lanzar diversifies instead of re-selecting the same pair
    # every time within the TTL window.
    cache_key = (_balance_bucket(balance), symbol or "")
    if symbol:
        cached = _auto_params_cache.get(cache_key)
        if cached and time.time() - cached[0] < SYMBOL_CACHE_TTL_SECONDS:
            return cached[1]

    try:
        if symbol:
            chosen_symbol = symbol
            selection = None
            selection_meta = {"method": "manual", "selection_skipped": True}
        else:
            running_symbols = {g["symbol"] for g in grid_service.list_grids(status="RUNNING")}
            selection = await pick_best_pair(
                balance=balance,
                max_risk_pct=float(MAX_RISK_PCT),
                leverage_max=LEVERAGE_BOUNDS[1],
                min_levels=LEVELS_BOUNDS[0],
                exclude_symbols=running_symbols,
                client=grid_service.binance
            )
            chosen_symbol = selection["selected"]["symbol"]
            selection_meta = {
                "method": "auto",
                "candidates_evaluated": selection["candidates_evaluated"],
                "candidates_passed_filters": selection["candidates_passed_filters"],
                "top_3": selection["top_3"],
                "excluded_running_symbols": selection.get("excluded_running_symbols", []),
                "selected_reason": (
                    f"Score {selection['selected']['score']:.2f}: "
                    f"ER={selection['selected']['er']:.2f}, "
                    f"vol={selection['selected']['volume_24h_usdt']/1e6:.0f}M USDT"
                )
            }

        result = await auto_derive_params(chosen_symbol, Decimal(str(balance)), client=grid_service.binance)
        result["symbol_selection"] = selection_meta
        excluded = selection_meta.get("excluded_running_symbols") if selection else None
        if excluded:
            warnings.append(f"Excluidos por tener grid RUNNING abierto: {', '.join(excluded)}")
        result["warnings"] = warnings
        result["code_version"] = CODE_VERSION

        # T13 (paso 1): vetoes deterministas a nivel de selección automática de par,
        # espejo de los criterios del prompt del LLM. Solo informativo (no fuerza
        # grid_viable) durante el periodo de observación.
        if selection:
            if not selection["top_3"]:
                result["veto_reasons"].append(
                    "Candidatos: top_3 vacío (no hay al menos 3 candidatos puntuados)"
                )
            if selection["candidates_passed_filters"] < 5:
                result["veto_reasons"].append(
                    f"Candidatos: {selection['candidates_passed_filters']} candidatos (< 5)"
                )

        if selection and len(selection["top_3"]) > 1:
            runner_up = selection["top_3"][1]
            result["reasoning"]["symbol"] = (
                f"{chosen_symbol} elegido: score {selection['selected']['score']:.2f} "
                f"vs {runner_up['symbol']} {runner_up['score']:.2f}"
            )
        elif selection:
            result["reasoning"]["symbol"] = (
                f"{chosen_symbol} elegido: score {selection['selected']['score']:.2f} (único candidato puntuado)"
            )
        if symbol:
            _auto_params_cache[cache_key] = (time.time(), result)
        return result
    except ValueError as e:
        # Symbol not found or invalid input
        if "not found" in str(e).lower() or "network" in str(e).lower():
            raise HTTPException(status_code=404, detail=str(e))
        else:
            raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"auto_derive_params failed: {e}")
        raise HTTPException(status_code=502, detail=f"Binance API error: {str(e)}")


# ==========================================
# BOT HEALTH EVENTS (T13 logging)
# ==========================================

@app.post("/api/v1/bot-health-events", tags=["Monitoring"])
async def create_bot_health_event(event: Dict[str, Any]):
    """
    Log a bot health event to Postgres (bot_health_events).
    Used by WF1 to record the deterministic-vs-LLM decision comparison (T13).
    Idempotent: safe to call multiple times.
    """
    if postgres_engine is None:
        raise HTTPException(status_code=503, detail="Postgres no disponible")

    from sqlalchemy import text
    from psycopg2.extras import Json

    event_type = event.get("event_type")
    if not event_type:
        raise HTTPException(status_code=422, detail="event_type es obligatorio")

    try:
        with postgres_engine.connect() as conn:
            conn.execute(
                text(
                    "INSERT INTO bot_health_events "
                    "(event_type, grid_id, symbol, severity, message, details) "
                    "VALUES (:event_type, :grid_id, :symbol, :severity, :message, :details)"
                ),
                {
                    "event_type": event_type,
                    "grid_id": event.get("grid_id"),
                    "symbol": event.get("symbol"),
                    "severity": event.get("severity", "info"),
                    "message": event.get("message"),
                    "details": Json(event.get("details")) if event.get("details") else None,
                },
            )
            conn.commit()
        return {"ok": True}
    except Exception as e:
        logger.error(f"bot_health_events insert failed: {e}")
        raise HTTPException(status_code=500, detail=f"Error insertando evento: {str(e)}")


# ==========================================
# KILL-SWITCH (T15)
# ==========================================

class KillSwitchRequest(BaseModel):
    """Cuerpo de POST /api/v1/kill-switch."""
    action: str   # "engage" | "disarm"
    reason: Optional[str] = None


@app.get("/api/v1/kill-switch", tags=["Monitoring"])
async def get_kill_switch_status():
    """Estado actual del kill-switch (activo, motivo y timestamp de activación)."""
    return grid_service.get_kill_switch_state()


@app.post("/api/v1/kill-switch", tags=["Monitoring"])
async def set_kill_switch(request: KillSwitchRequest):
    """
    Engage/disarm el kill-switch. Engage cierra todos los grids RUNNING
    (trigger_condition=KILL_SWITCH) y bloquea la creación de nuevos grids;
    disarm solo lo desbloquea (no reabre grids). /pausar y /reanudar (WF3)
    llaman este endpoint con action engage/disarm.
    """
    action = request.action.lower()
    if action not in ("engage", "disarm"):
        raise HTTPException(status_code=422, detail="action debe ser 'engage' o 'disarm'")
    if action == "engage":
        return await grid_service.engage_kill_switch(request.reason or "MANUAL")
    return await grid_service.disarm_kill_switch()


@app.post("/api/v1/kill-switch/check", tags=["Monitoring"])
async def check_daily_drawdown():
    """
    Evalúa la guardia de drawdown diario (T15): si el PnL del día (cierres +
    no realizado) cae bajo el umbral, ENGAGE automático y cierra los grids.
    Idempotente: si el kill-switch ya está activo no hace nada. También corre
    al inicio de cada POST /refresh (sin llamada extra de n8n).
    """
    return await grid_service.check_daily_drawdown() or {"active": False, "reason": None, "closed_grids": []}


# ==========================================
# ERROR HANDLERS
# ==========================================

@app.exception_handler(ValueError)
async def value_error_handler(request, exc):
    """Handle ValueError exceptions"""
    return JSONResponse(
        status_code=400,
        content={"detail": str(exc)}
    )


@app.exception_handler(Exception)
async def general_exception_handler(request, exc):
    """Handle unexpected exceptions"""
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"}
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        app,
        host=settings.FASTAPI_HOST,
        port=settings.FASTAPI_PORT,
        reload=settings.DEBUG_MODE
    )
