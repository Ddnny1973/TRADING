"""GET /api/v1/account/exposure: posiciones y órdenes reales cruzadas con los grids."""

from unittest.mock import AsyncMock

import pytest

from app.main import grid_service
from app.services.exposure import summarize_exposure

POSITIONS = [
    {"symbol": "ETHUSDT", "positionAmt": "-0.020", "entryPrice": "2325.34",
     "markPrice": "1518.93", "unRealizedProfit": "16.13", "liquidationPrice": "0"},
    {"symbol": "SOLUSDT", "positionAmt": "0.5", "entryPrice": "90",
     "markPrice": "92", "unRealizedProfit": "1.0", "liquidationPrice": "50"},
    {"symbol": "ZECUSDT", "positionAmt": "0.000", "entryPrice": "0.0",
     "markPrice": "714", "unRealizedProfit": "0", "liquidationPrice": "0"},
]
ORDERS = [
    {"orderId": 11, "symbol": "SOLUSDT", "side": "SELL", "type": "LIMIT",
     "price": "95", "origQty": "0.1", "executedQty": "0", "reduceOnly": False, "time": 1},
    {"orderId": 99, "symbol": "HYPEUSDT", "side": "BUY", "type": "LIMIT",
     "price": "78.9", "origQty": "0.08", "executedQty": "0", "reduceOnly": False, "time": 1},
]
GRIDS = [{"id": "g1", "symbol": "SOLUSDT", "orders": [{"id": "11"}]}]


def test_marks_orphan_positions_and_orders():
    e = summarize_exposure(POSITIONS, ORDERS, GRIDS)
    assert [(p["symbol"], p["orphan"]) for p in e["positions"]] == [("ETHUSDT", True), ("SOLUSDT", False)]
    assert [(o["order_id"], o["orphan"]) for o in e["open_orders"]] == [("11", False), ("99", True)]
    assert not e["clean"] and e["orphan_positions"] == 1 and e["orphan_orders"] == 1
    assert e["unrealized_pnl_orphans"] == pytest.approx(16.13)
    assert e["unrealized_pnl_grids"] == pytest.approx(1.0)
    assert e["positions"][0]["notional"] == pytest.approx(30.3786)


def test_unknown_order_is_orphan_even_if_symbol_has_grid():
    order = {**ORDERS[0], "orderId": 12}
    assert summarize_exposure([], [order], GRIDS)["orphan_orders"] == 1


def test_clean_account():
    e = summarize_exposure([POSITIONS[2]], [], [])
    assert e["clean"] and e["positions"] == []


def test_endpoint(client, monkeypatch):
    monkeypatch.setattr(grid_service.binance, "get_all_positions", AsyncMock(return_value=POSITIONS))
    monkeypatch.setattr(grid_service.binance, "get_all_open_orders", AsyncMock(return_value=[]))
    r = client.get("/api/v1/account/exposure")
    assert r.status_code == 200
    assert r.json()["orphan_positions"] == 2  # sin grids RUNNING, todo es huérfano


@pytest.mark.parametrize("failing", ["get_all_positions", "get_all_open_orders"])
def test_endpoint_never_reports_clean_when_binance_fails(client, monkeypatch, failing):
    for name in ("get_all_positions", "get_all_open_orders"):
        monkeypatch.setattr(grid_service.binance, name,
                            AsyncMock(return_value=None if name == failing else []))
    assert client.get("/api/v1/account/exposure").status_code == 502
