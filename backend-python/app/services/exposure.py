"""
Exposición real de la cuenta vista desde Binance y cruzada con los grids del bot.

Responde "¿hay algo abierto que nadie vigila?" sin entrar al servidor:
- posición sin grid RUNNING del mismo símbolo → inventario huérfano;
- orden abierta que ningún grid RUNNING tiene registrada → orden zombi.

Solo lectura: no cancela ni cierra nada.
"""

from decimal import Decimal
from typing import Any, Dict, List, Set


class ExposureUnavailable(RuntimeError):
    """Binance no respondió: no se puede afirmar que la cuenta esté limpia."""


def summarize_exposure(positions: List[Dict[str, Any]], orders: List[Dict[str, Any]],
                       running_grids: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Cruza posiciones y órdenes de Binance con los grids RUNNING (puro, testeable)."""
    grid_by_symbol = {g["symbol"]: g["id"] for g in running_grids}
    known_orders: Set[str] = {str(o["id"]) for g in running_grids for o in g.get("orders", [])}

    open_positions = []
    for p in positions:
        amt = Decimal(str(p.get("positionAmt") or 0))
        if amt == 0:
            continue
        mark = float(p.get("markPrice") or 0)
        grid_id = grid_by_symbol.get(p["symbol"])
        open_positions.append({
            "symbol": p["symbol"],
            "position_amt": float(amt),
            "entry_price": float(p.get("entryPrice") or 0),
            "mark_price": mark,
            "notional": abs(float(amt)) * mark,
            "unrealized_pnl": float(p.get("unRealizedProfit") or 0),
            "liquidation_price": float(p.get("liquidationPrice") or 0),
            "grid_id": grid_id,
            "orphan": grid_id is None,
        })

    open_orders = [{
        "order_id": str(o.get("orderId")),
        "symbol": o.get("symbol"),
        "side": o.get("side"),
        "type": o.get("type"),
        "price": float(o.get("price") or 0),
        "quantity": float(o.get("origQty") or 0),
        "executed_quantity": float(o.get("executedQty") or 0),
        "reduce_only": bool(o.get("reduceOnly")),
        "time": o.get("time"),
        "orphan": str(o.get("orderId")) not in known_orders,
    } for o in orders]

    orphan_positions = sum(p["orphan"] for p in open_positions)
    orphan_orders = sum(o["orphan"] for o in open_orders)
    return {
        "clean": orphan_positions == 0 and orphan_orders == 0,
        "orphan_positions": orphan_positions,
        "orphan_orders": orphan_orders,
        "unrealized_pnl_grids": sum(p["unrealized_pnl"] for p in open_positions if not p["orphan"]),
        "unrealized_pnl_orphans": sum(p["unrealized_pnl"] for p in open_positions if p["orphan"]),
        "positions": open_positions,
        "open_orders": open_orders,
        "running_grids": len(running_grids),
    }


async def build_exposure(grid_service) -> Dict[str, Any]:
    """Consulta Binance y cruza con SQLite. Lanza ExposureUnavailable si falta un dato."""
    positions = await grid_service.binance.get_all_positions()
    orders = await grid_service.binance.get_all_open_orders()
    if positions is None or orders is None:
        raise ExposureUnavailable("Binance no devolvió posiciones u órdenes abiertas")
    running = [g for g in (grid_service.get_grid(r["id"])
                           for r in grid_service.list_grids(status="RUNNING")) if g]
    return summarize_exposure(positions, orders, running)
