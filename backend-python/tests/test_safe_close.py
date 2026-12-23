"""
Cierres que no abandonan inventario:
- respaldo sin reduceOnly SOLO ante el rechazo -2022 (HYPE, 2026-11-23);
- cancelación verificada por ID;
- re-centrado fallido que cierra en vez de dejar la posición sin dueño (ENA, 2026-12-05).
"""

import asyncio
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.database import connection
from app.main import grid_service
from app.services.binance_client import BinanceClient

PAYLOAD = {"symbol": "BTCUSDT", "lower_price": 40000.0, "upper_price": 45000.0,
           "levels": 10, "grid_type": "GEOMETRIC", "quantity_per_order": 0.002}


@pytest.fixture
def grid(client):
    r = client.post("/api/v1/grids", json=PAYLOAD)
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture
def events(monkeypatch):
    log = []
    monkeypatch.setattr(grid_service, "_log_bot_health_event",
                        lambda event_type, *a, **k: log.append(event_type))
    return log


class FakeExchange:
    """Posición simulada: responde a los cierres como Binance."""

    def __init__(self, mocks, position, reject_code=None, executes_anyway=False, stale_reads=0):
        self.position = Decimal(position)
        self.reject_code, self.executes_anyway = reject_code, executes_anyway
        self.stale_reads, self.stale_value = stale_reads, self.position
        self.calls = []
        mocks["place_market_close"].side_effect = self.close
        mocks["get_position"].side_effect = self.read

    async def close(self, symbol, amt, reduce_only=True):
        self.calls.append((Decimal(amt), reduce_only))
        if reduce_only and self.reject_code is not None:
            grid_service.binance.last_close_error = {"code": self.reject_code, "msg": "x"}
            if self.executes_anyway:
                self.position -= Decimal(amt)
            return None
        self.position -= Decimal(amt)
        return {"orderId": 1}

    async def read(self, symbol):
        if self.calls and self.stale_reads > 0:
            self.stale_reads -= 1
            return {"positionAmt": str(self.stale_value)}
        return {"positionAmt": str(self.position)}


def test_reduce_only_rejected_falls_back_to_plain_market(client, mock_binance, grid, events):
    ex = FakeExchange(mock_binance, "-0.11", reject_code=-2022)
    r = client.delete(f"/api/v1/grids/{grid['id']}")
    assert r.status_code == 200 and r.json()["status"] == "CANCELED"
    assert ex.calls == [(Decimal("-0.11"), True), (Decimal("-0.11"), False)]
    assert ex.position == 0 and events == []


@pytest.mark.parametrize("code", [None, -1001, -2019])
def test_other_errors_never_use_the_fallback(client, mock_binance, grid, events, code):
    ex = FakeExchange(mock_binance, "0.05", reject_code=code or 0)
    grid_service.binance.last_close_error = {"code": code, "msg": "x"}
    r = client.delete(f"/api/v1/grids/{grid['id']}")
    assert r.status_code == 400
    assert all(reduce_only for _, reduce_only in ex.calls)
    assert events == ["CLOSE_FAILED"]
    assert grid_service.get_grid(grid["id"])["status"] == "RUNNING"  # WF2 reintenta


def test_timeout_that_did_execute_counts_as_closed(client, mock_binance, grid, events):
    ex = FakeExchange(mock_binance, "0.05", reject_code=0, executes_anyway=True)
    assert client.delete(f"/api/v1/grids/{grid['id']}").status_code == 200
    assert len(ex.calls) == 1 and ex.position == 0 and events == []


def test_stale_position_read_is_not_reported_as_residual(client, mock_binance, grid, events):
    FakeExchange(mock_binance, "0.05", stale_reads=2)
    assert client.delete(f"/api/v1/grids/{grid['id']}").status_code == 200
    assert events == []


def test_unreadable_position_keeps_grid_running(client, mock_binance, grid):
    mock_binance["get_position"].return_value = None
    assert client.delete(f"/api/v1/grids/{grid['id']}").status_code == 400
    assert grid_service.get_grid(grid["id"])["status"] == "RUNNING"


def test_surviving_orders_are_cancelled_by_id(client, mock_binance, grid, events):
    mock_binance["get_open_orders"].side_effect = [[{"orderId": 77}], []]
    assert client.delete(f"/api/v1/grids/{grid['id']}").status_code == 200
    mock_binance["cancel_order"].assert_awaited_once_with("BTCUSDT", 77)
    assert events == []


def test_orders_that_refuse_to_die_are_reported(client, mock_binance, grid, events):
    mock_binance["get_open_orders"].return_value = [{"orderId": 77}]
    assert client.delete(f"/api/v1/grids/{grid['id']}").status_code == 200
    assert events == ["ZOMBIE_ORDERS"]


def _closure(grid_id):
    conn = connection.get_sqlite_connection()
    try:
        return conn.execute("SELECT trigger_condition, failure_reason FROM grid_closures WHERE grid_id = ?",
                            (grid_id,)).fetchall()
    finally:
        conn.close()


def test_failed_recenter_closes_the_inventory(client, mock_binance, grid, events, monkeypatch):
    ex = FakeExchange(mock_binance, "0.01")
    monkeypatch.setattr(grid_service, "create_grid", AsyncMock(side_effect=ValueError("step too small")))
    result = asyncio.run(grid_service.recenter_grid(grid["id"]))
    assert result["triggered"] == "RECENTER_FAILED"
    assert ex.position == 0
    assert grid_service.get_grid(grid["id"])["status"] == "CANCELED"
    rows = _closure(grid["id"])
    assert [(r["trigger_condition"], r["failure_reason"]) for r in rows] == [("RECENTER_FAILED", "step too small")]
    assert events == ["RECENTER_FAILED"]


def test_failed_recenter_with_failed_close_stays_running(client, mock_binance, grid, events, monkeypatch):
    FakeExchange(mock_binance, "0.01", reject_code=-1001)
    monkeypatch.setattr(grid_service, "create_grid", AsyncMock(side_effect=ValueError("x")))
    with pytest.raises(ValueError):
        asyncio.run(grid_service.recenter_grid(grid["id"]))
    assert grid_service.get_grid(grid["id"])["status"] == "RUNNING"
    assert events == ["RECENTER_FAILED", "CLOSE_FAILED"]


def test_recenter_aborts_untouched_if_position_unreadable(client, mock_binance, grid):
    mock_binance["get_position"].return_value = None
    with pytest.raises(ValueError):
        asyncio.run(grid_service.recenter_grid(grid["id"]))
    assert grid_service.get_grid(grid["id"])["status"] == "RUNNING"
    assert _closure(grid["id"]) == []


def test_recenter_endpoint_reports_failure(client, mock_binance, grid, monkeypatch):
    FakeExchange(mock_binance, "0.01")
    monkeypatch.setattr(grid_service, "create_grid", AsyncMock(side_effect=ValueError("step")))
    assert client.post(f"/api/v1/grids/{grid['id']}/recenter").status_code == 409


def test_close_response_includes_total_pnl(client, mock_binance, grid):
    assert client.delete(f"/api/v1/grids/{grid['id']}").json()["total_pnl"] == 0.0


@pytest.mark.parametrize("text,code", [('{"code":-2022,"msg":"ReduceOnly Order is rejected."}', -2022),
                                       ("<html>502</html>", None), ("[1]", None)])
def test_parse_error(text, code):
    assert BinanceClient._parse_error(text)["code"] == code
