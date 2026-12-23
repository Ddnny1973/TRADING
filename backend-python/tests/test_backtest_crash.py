"""Rebote tras caídas: señal sin mirar el futuro, costos, agrupación por día y cartera."""

import math

import pytest

from app.backtest.crash import CrashConfig, CrashTrade, Hours, daily_stats, find_trades, membership, perp_symbols, portfolio


def crash_rows(n=120, at=50, drop=0.12, rebound=0.05):
    """Precio 100 plano; en la hora `at` cae `drop` con volumen x20 y luego rebota."""
    rows = {}
    for h in range(n):
        c = 100.0 if h < at else 100 * (1 - drop) if h == at else 100 * (1 - drop) * (1 + rebound)
        rows[h] = (100.0 if h <= at else 100 * (1 - drop) if h == at + 1 else c, c, 20.0 if h == at else 1.0)
    return rows


DAYS = set(range(10))


def test_enters_next_open_and_pays_costs():
    trades = find_trades("A", Hours(crash_rows()), DAYS, CrashConfig())
    assert [(t.entry_hour, t.exit_hour) for t in trades] == [(51, 75)]
    cost = 0.0015
    assert trades[0].ret == pytest.approx(1.05 * (1 - cost) - (1 + cost))


def test_signal_ignores_the_future():
    rows = crash_rows()
    altered = {h: (o * 3, c * 3, v * 9) if h > 51 else (o, c, v) for h, (o, c, v) in rows.items()}
    a = find_trades("A", Hours(rows), DAYS, CrashConfig())
    b = find_trades("A", Hours(altered), DAYS, CrashConfig())
    assert a[0].entry_hour == b[0].entry_hour


def test_filters_volume_drop_and_universe():
    rows = crash_rows()
    quiet = {h: (o, c, 1.0) for h, (o, c, _) in rows.items()}
    assert find_trades("A", Hours(quiet), DAYS, CrashConfig()) == []
    assert len(find_trades("A", Hours(quiet), DAYS, CrashConfig(volume_mult=0))) == 1
    assert find_trades("A", Hours(rows), DAYS, CrashConfig(drop=0.13)) == []
    assert find_trades("A", Hours(rows), {0, 1}, CrashConfig()) == []


def test_missing_exit_uses_last_known_close():
    rows = {h: v for h, v in crash_rows().items() if h <= 60}
    t = find_trades("A", Hours(rows), DAYS, CrashConfig())[0]
    assert t.exit_hour == 61
    assert t.ret == pytest.approx(1.05 * 0.9985 - 1.0015)


def test_mirror_sells_after_a_rise():
    rows = {h: (200 - o, 200 - c, v) for h, (o, c, v) in crash_rows().items()}
    t = find_trades("A", Hours(rows), DAYS, CrashConfig(side=-1))[0]
    assert t.entry_hour == 51 and t.ret > 0


def test_same_day_trades_count_as_one_observation():
    trades = [CrashTrade("A", 1, 2, 0.1), CrashTrade("B", 2, 3, 0.3),
              CrashTrade("A", 30, 31, 0.0), CrashTrade("A", 60, 61, -0.1)]
    s = daily_stats(trades)
    assert s["trades"] == 4 and s["days"] == 3
    assert s["mean"] == pytest.approx(0.1 / 3)


def test_portfolio_compounds_and_measures_drawdown():
    b = Hours({h: (100.0, 50.0 if h == 5 else 100.0, 1.0) for h in range(400)})
    t = CrashTrade("A", 1, 10, 0.2)
    p = portfolio([t], {"A": b}, 0, 365 * 24)
    assert p["final"] == pytest.approx(1020)
    assert p["drawdown"] == pytest.approx(0.05)
    assert math.isclose(p["annual"], 0.02, rel_tol=1e-6)


def test_membership_uses_only_previous_days():
    flat = {d: (1.0, 1.0, 1.0, 1.0, 10.0) for d in range(0, 131)}
    rising = {d: (1.0, 1.0, 1.0, 1.0, 1e6 if d == 130 else 1.0) for d in range(0, 131)}
    m = membership({"FLAT": flat, "UP": rising}, 129, 132, 1)
    assert m == {"FLAT": {129, 130}, "UP": {131}}


def test_spot_candles_are_not_taken_as_perpetuals(tmp_path):
    for name in ("BTCUSDT_1d.csv", "BTCUSDT_spot_1d.csv", "BTCUSDT_funding.csv"):
        (tmp_path / name).write_text("", encoding="utf-8")
    assert perp_symbols(str(tmp_path)) == ["BTCUSDT"]
