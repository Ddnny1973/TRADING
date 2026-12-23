"""
Resumen diario del bot, SOLO LECTURA (únicamente GET al backend).

    python scripts/seguimiento_diario.py

Credenciales: variables de usuario TRADING_DASH_USER / TRADING_DASH_PASS. No se
imprimen ni se guardan. Termina con código 1 si hay alertas y 2 si no pudo medir.
"""

import base64
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

BASE = os.environ.get("TRADING_BASE_URL", "https://trading.gestorconsultoria.com.co")


def _env(name: str) -> str:
    value = os.environ.get(name)
    if not value and sys.platform == "win32":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                value = winreg.QueryValueEx(key, name)[0]
        except FileNotFoundError:
            value = None
    if not value:
        sys.exit(f"Falta la variable de usuario {name}")
    return value


def _get(path: str):
    token = base64.b64encode(f"{_env('TRADING_DASH_USER')}:{_env('TRADING_DASH_PASS')}".encode()).decode()
    req = urllib.request.Request(BASE + path, headers={
        "Authorization": f"Basic {token}", "User-Agent": "trading-seguimiento/1.0"})
    with urllib.request.urlopen(req, timeout=90) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _utc(text: str) -> datetime:
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def main() -> int:
    now = datetime.now(timezone.utc)
    alerts = []
    health = _get("/health")
    grids = _get("/api/v1/grids")
    dash = _get("/api/v1/dashboard/data")

    print(f"# Seguimiento {now:%Y-%m-%d %H:%M} UTC · backend {health['code_version']}")
    ks = health["kill_switch"]
    if ks["active"]:
        hours = (now - _utc(ks["triggered_at"])).total_seconds() / 3600
        alerts.append(f"Kill-switch activo hace {hours:.1f} h: {ks['reason']}")

    print("\n## Resultado neto según Binance (USD)")
    for days in (1, 7, 28):
        s = _get(f"/api/v1/account/income-summary?days={days}")
        by = s["by_symbol"]
        worst = ", ".join(f"{k} {v['net']:+.2f}" for k, v in list(by.items())[:2])
        best = ", ".join(f"{k} {v['net']:+.2f}" for k, v in list(by.items())[-2:])
        print(f"- {days:>2} d: {s['net_trading']:+.2f} (peores: {worst or '-'} | mejores: {best or '-'})")
    if s.get("account"):
        print(f"- No realizado de la cuenta: {s['account']['unrealized_pnl']:+.2f}")

    running = [g for g in grids if g["status"] == "RUNNING"]
    print(f"\n## Grids abiertos: {len(running)}")
    for g in running:
        pnl = _get(f"/api/v1/grids/{g['id']}/pnl")
        age = (now - _utc(g["created_at"])).total_seconds() / 3600
        print(f"- {g['symbol']} {g['grid_mode']} {age:.0f} h: {float(pnl['total_pnl']):+.2f}")
    if not running and not ks["active"]:
        alerts.append("Sin grids abiertos y sin kill-switch")

    closed = [g for g in dash["closed_grids"] if _utc(g["closed_at"]) >= now - timedelta(hours=24)]
    print(f"\n## Cierres de las últimas 24 h: {len(closed)} "
          f"({sum(g['total_pnl'] for g in closed):+.2f} según el bot)")
    for g in closed:
        print(f"- {g['closed_at'][11:16]} {g['symbol']} {g['trigger_condition']} {g['total_pnl']:+.2f}")
    stops = {}
    for g in closed:
        if g["trigger_condition"] == "STOP_LOSS":
            stops[g["symbol"]] = stops.get(g["symbol"], 0) + 1
    alerts += [f"{n} stops de {sym} en 24 h" for sym, n in stops.items() if n >= 2]

    # Un grid CANCELED sin cierre registrado suele ser un re-centrado que falló
    # y dejó la posición sin dueño (caso ENA del 2026-12-05).
    logged = {g["grid_id"] for g in dash["per_grid"] if g.get("closed_at")}
    snapshotted = {g["grid_id"] for g in dash["per_grid"]}
    for g in grids:
        if (g["status"] == "CANCELED" and g["id"] in snapshotted - logged
                and _utc(g["created_at"]) >= now - timedelta(days=14)):
            alerts.append(f"Grid {g['id'][:8]} {g['symbol']} cancelado sin cierre registrado")

    print("\n## Exposición")
    try:
        e = _get("/api/v1/account/exposure")
        for p in e["positions"]:
            tag = "HUÉRFANA" if p["orphan"] else "con grid"
            print(f"- {p['symbol']} {p['position_amt']:g} ({tag}): {p['unrealized_pnl']:+.2f}")
            if p["orphan"]:
                alerts.append(f"Posición huérfana {p['symbol']} {p['position_amt']:g}")
        if e["orphan_orders"]:
            alerts.append(f"{e['orphan_orders']} órdenes zombis en Binance")
        if not e["positions"]:
            print("- Sin posiciones")
    except urllib.error.HTTPError as err:
        print(f"- No disponible (HTTP {err.code}): no se puede descartar inventario huérfano")

    print(f"\n## Alertas: {len(alerts)}")
    for a in alerts:
        print(f"- ⚠️ {a}")
    return 1 if alerts else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        sys.exit(main())
    except (urllib.error.URLError, TimeoutError) as err:
        print(f"No se pudo medir: {err}")
        sys.exit(2)
