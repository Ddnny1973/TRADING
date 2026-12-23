"""
Backtest de REBOTE TRAS CAÍDAS BRUSCAS (hipótesis, no es lo que corre el bot).

Regla, sobre velas de 1 h: si el precio cae `drop` o más en `lookback` horas con
volumen anormal, compra a la apertura de la hora siguiente y vende `hold` horas
después. El universo de cada día se arma solo con datos anteriores a ese día.

    python -m app.backtest.crash

Usa las velas diarias que ya guardó `app.backtest.trend` (solo caché) y baja las
de 1 h de mainnet a `backtest_data/crash/`. Criterios de aprobación y límites en
docs/analisis-bot/12-rebote-tras-caidas.md.
"""

import argparse
import glob
import math
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Dict, List, Optional, Set, Tuple

import numpy as np

from app.backtest.data import _http_get_json
from app.backtest.trend import DAY_MS, TrendBacktest, TrendConfig, _read_csv, _write_csv, load_daily

HOUR_MS = 60 * 60 * 1000
_CHUNK = 499            # velas por petición: peso 2 en Binance
_REQ_PER_SECOND = 14    # ≈ 1.700 de peso por minuto, bajo el límite de 2.400


@dataclass(frozen=True)
class CrashConfig:
    drop: float = 0.10
    lookback: int = 4
    hold: int = 24
    volume_mult: float = 2.0
    side: int = 1               # +1 compra la caída; -1 vende la subida (espejo)
    fee: float = 0.0005
    slippage: float = 0.0010
    shift_hours: int = 0        # placebo: misma operación, desplazada en el tiempo


@dataclass(frozen=True)
class CrashTrade:
    symbol: str
    entry_hour: int
    exit_hour: int
    ret: float                  # neto de comisión y slippage


class Hours:
    """Velas de 1 h en arreglos densos por hora; NaN donde no hay dato."""

    def __init__(self, rows: Dict[int, Tuple[float, float, float]]):
        self.h0 = min(rows)
        n = max(rows) - self.h0 + 1
        self.open, self.close = np.full(n, np.nan), np.full(n, np.nan)
        self.vol = np.full(n, np.nan)
        for h, (o, c, v) in rows.items():
            i = h - self.h0
            self.open[i], self.close[i], self.vol[i] = o, c, v


def _trade_return(b: Hours, i: int, cfg: CrashConfig) -> Optional[Tuple[int, float]]:
    """(índice de salida, retorno neto) entrando a la apertura de la hora i."""
    if i < 0 or i >= len(b.open) or math.isnan(b.open[i]):
        return None
    j = i + cfg.hold
    if j < len(b.open) and not math.isnan(b.open[j]):
        out = b.open[j]
    else:  # sin vela de salida (par retirado o hueco): último cierre conocido
        seen = np.flatnonzero(~np.isnan(b.close[i:j]))
        if not len(seen):
            return None
        j = i + int(seen[-1]) + 1
        out = b.close[j - 1]
    cost = cfg.fee + cfg.slippage
    entry = b.open[i] * (1 + cfg.side * cost)
    exit_ = out * (1 - cfg.side * cost)
    return j, cfg.side * (exit_ - entry) / b.open[i]


def find_trades(symbol: str, b: Hours, days: Set[int], cfg: CrashConfig) -> List[CrashTrade]:
    """`days`: días UTC en que el par está en el universo (la señal debe cerrar ese día)."""
    L, n = cfg.lookback, len(b.close)
    if n < L + 25:
        return []
    ret = np.full(n, np.nan)
    ret[L:] = b.close[L:] / b.close[:-L] - 1
    csum = np.concatenate([[0.0], np.cumsum(np.nan_to_num(b.vol))])
    holes = np.concatenate([[0], np.cumsum(np.isnan(b.vol))])
    trades: List[CrashTrade] = []
    free_from = 0
    for i in np.flatnonzero(cfg.side * ret <= -cfg.drop):
        i = int(i)
        entry = i + 1
        start = i + 1 - L - 24
        if entry < free_from or start < 0 or holes[i + 1] != holes[start]:
            continue
        if (b.h0 + i) // 24 not in days:
            continue
        normal = (csum[start + 24] - csum[start]) / 24 * L
        if csum[i + 1] - csum[start + 24] < cfg.volume_mult * normal:
            continue
        free_from = entry + cfg.hold
        result = _trade_return(b, entry + cfg.shift_hours, cfg)
        if result is not None:
            j, r = result
            trades.append(CrashTrade(symbol, b.h0 + entry + cfg.shift_hours, b.h0 + j, r))
    return trades


def daily_stats(trades: List[CrashTrade]) -> Dict[str, float]:
    """Cada día de entrada es una observación: las caídas llegan en grupo."""
    by_day: Dict[int, List[float]] = {}
    for t in trades:
        by_day.setdefault(t.entry_hour // 24, []).append(t.ret)
    x = np.array([np.mean(v) for v in by_day.values()])
    if len(x) < 3:
        return {"trades": len(trades), "days": len(x), "mean": float("nan"), "t": float("nan"),
                "median": float("nan"), "without_best5": float("nan"), "win": float("nan")}
    return {"trades": len(trades), "days": len(x), "mean": float(x.mean()),
            "t": float(x.mean() / (x.std(ddof=1) / math.sqrt(len(x)))),
            "median": float(np.median(x)), "win": float((x > 0).mean()),
            "without_best5": float(np.sort(x)[:-5].mean()) if len(x) > 8 else float("nan")}


def portfolio(trades: List[CrashTrade], hours: Dict[str, Hours], start_h: int, end_h: int,
              balance: float = 1000.0, max_positions: int = 10) -> Dict[str, float]:
    """Capital hora a hora: 1/max_positions del capital por operación, marcado al cierre."""
    entries: Dict[int, List[CrashTrade]] = {}
    for t in trades:
        entries.setdefault(t.entry_hour, []).append(t)
    cash, peak, dd, skipped = balance, balance, 0.0, 0
    live: List[Tuple[CrashTrade, float, float]] = []    # operación, nocional, último retorno
    for h in range(start_h, end_h + 1):
        done = [x for x in live if x[0].exit_hour <= h]
        cash += sum(size * t.ret for t, size, _ in done)
        live = [x for x in live if x[0].exit_hour > h]
        marked = []
        for t, size, last in live:
            b = hours[t.symbol]
            c, o = b.close[h - b.h0], b.open[t.entry_hour - b.h0]
            marked.append((t, size, last if math.isnan(c) else c / o - 1))
        live = marked
        equity = cash + sum(size * r for _, size, r in live)
        for t in entries.get(h, []):
            if len(live) >= max_positions or equity <= 0:
                skipped += 1
            else:
                live.append((t, equity / max_positions, 0.0))
        peak = max(peak, equity)
        dd = max(dd, 1 - equity / peak)
    equity = cash + sum(size * t.ret for t, size, _ in live)
    years = (end_h - start_h) / 24 / 365
    return {"final": equity, "annual": (max(equity, 0.0) / balance) ** (1 / years) - 1,
            "drawdown": dd, "skipped": skipped}


# --------------------------------------------------------------------- datos

_lock = threading.Lock()
_next_slot = [0.0]


def _throttle() -> None:
    with _lock:
        now = time.monotonic()
        slot = max(now, _next_slot[0])
        _next_slot[0] = slot + 1.0 / _REQ_PER_SECOND
    time.sleep(max(0.0, slot - now))


def load_hours(symbol: str, wanted: Set[int], cache_dir: str, offline: bool) -> Optional[Hours]:
    """`wanted`: horas necesarias; solo se piden las que no se hayan pedido ya."""
    path = os.path.join(cache_dir, f"{symbol}_1h.csv")
    done_path = os.path.join(cache_dir, f"{symbol}_asked.csv")
    rows = {int(r[0]): (float(r[1]), float(r[2]), float(r[3])) for r in _read_csv(path)}
    asked = {h for r in _read_csv(done_path) for h in range(int(r[0]), int(r[1]))}
    missing = sorted(wanted - asked)
    if missing and not offline:
        i = 0
        while i < len(missing):
            first = missing[i]
            last = first + _CHUNK
            _throttle()
            for k in _http_get_json("/fapi/v1/klines", {
                    "symbol": symbol, "interval": "1h", "startTime": first * HOUR_MS,
                    "endTime": last * HOUR_MS - 1, "limit": _CHUNK}):
                rows[int(k[0]) // HOUR_MS] = (float(k[1]), float(k[4]), float(k[7]))
            asked.update(range(first, last))
            while i < len(missing) and missing[i] < last:
                i += 1
        ranges, hs = [], sorted(asked)
        for h in hs:
            if ranges and ranges[-1][1] == h:
                ranges[-1][1] = h + 1
            else:
                ranges.append([h, h + 1])
        _write_csv(path, [(h, *map(repr, v)) for h, v in sorted(rows.items())])
        _write_csv(done_path, [tuple(r) for r in ranges])
    return Hours(rows) if rows else None


def perp_symbols(trend_dir: str) -> List[str]:
    """Pares con velas diarias en caché, sin las de contado (`*_spot`, del doc 08)."""
    names = (os.path.basename(p)[:-len("_1d.csv")] for p in glob.glob(os.path.join(trend_dir, "*_1d.csv")))
    return sorted(n for n in names if not n.endswith("_spot"))


def membership(daily: Dict[str, dict], start_day: int, end_day: int, size: int) -> Dict[str, Set[int]]:
    """{par: días en que está en el universo}, con el ranking del día ANTERIOR."""
    ranker = TrendBacktest(daily, {}, {}, TrendConfig(universe_size=size), start_day, end_day)
    out: Dict[str, Set[int]] = {}
    for day in range(start_day, end_day):
        for s in ranker.universe(day - 1):
            out.setdefault(s, set()).add(day)
    return out


VARIANTS = [("caída 7 %", {"drop": 0.07}), ("caída 15 %", {"drop": 0.15}),
            ("ventana 2 h", {"lookback": 2}), ("ventana 8 h", {"lookback": 8}),
            ("salida 12 h", {"hold": 12}), ("salida 48 h", {"hold": 48}),
            ("sin filtro de volumen", {"volume_mult": 0.0}), ("volumen x3", {"volume_mult": 3.0})]
CONTROLS = [("placebo +7 días", {"shift_hours": 168}), ("espejo: vender subidas", {"side": -1})]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.backtest.crash", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", default="2022-11-11")
    ap.add_argument("--reserve", default="2025-11-11", help="inicio del tramo reservado")
    ap.add_argument("--end", default="2026-11-11")
    ap.add_argument("--universe", type=int, default=40)
    ap.add_argument("--cache-dir", default="backtest_data")
    ap.add_argument("--offline", action="store_true")
    args = ap.parse_args(argv)
    start, reserve, end = (int(np.datetime64(d, "D").astype(int)) for d in (args.start, args.reserve, args.end))

    trend_dir = os.path.join(args.cache_dir, "trend")
    daily = {s: load_daily(s, 0, end * DAY_MS, trend_dir, offline=True) for s in perp_symbols(trend_dir)}
    members = membership({s: b for s, b in daily.items() if b}, start, end, args.universe)

    crash_dir = os.path.join(args.cache_dir, "crash")
    os.makedirs(crash_dir, exist_ok=True)

    def fetch(item):
        s, days = item
        # 2 días antes (volumen normal) y 10 después (salida a 48 h y placebo a 7 días)
        wanted = {h for d in days for h in range((d - 2) * 24, min(d + 10, end) * 24)}
        try:
            return s, load_hours(s, wanted, crash_dir, args.offline)
        except RuntimeError as e:
            print(f"SIN DATOS {s} ({len(days)} días en el universo): {e}", file=sys.stderr)
            return s, None

    with ThreadPoolExecutor(8) as pool:
        hours = {s: b for s, b in pool.map(fetch, sorted(members.items())) if b is not None}
    print(f"Universo: {len(members)} pares, {len(hours)} con velas de 1 h", file=sys.stderr)

    def run(cfg: CrashConfig, lo: int, hi: int) -> List[CrashTrade]:
        out = []
        for s, b in hours.items():
            out += [t for t in find_trades(s, b, members[s], cfg) if lo * 24 <= t.entry_hour < hi * 24]
        return out

    base = CrashConfig()
    print(f"{'variante':<24}{'tramo':<12}{'ops':>6}{'días':>6}{'media%':>8}{'t':>7}"
          f"{'mediana%':>10}{'ganan%':>8}{'sin5mej%':>10}")
    for name, change in [("BASE", {})] + VARIANTS + CONTROLS:
        for label, lo, hi in (("desarrollo", start, reserve), ("reservado", reserve, end)):
            r = daily_stats(run(replace(base, **change), lo, hi))
            print(f"{name:<24}{label:<12}{r['trades']:>6}{r['days']:>6}{r['mean'] * 100:>8.2f}{r['t']:>7.2f}"
                  f"{r['median'] * 100:>10.2f}{r['win'] * 100:>8.0f}{r['without_best5'] * 100:>10.2f}")
    for label, lo, hi in (("4 años", start, end), ("desarrollo", start, reserve), ("reservado", reserve, end)):
        p = portfolio(run(base, lo, hi), hours, lo * 24, hi * 24)
        print(f"Cartera {label}: {p['final']:.0f} USD, {p['annual'] * 100:+.1f} %/año, "
              f"drawdown {p['drawdown'] * 100:.1f} %, descartadas {p['skipped']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
