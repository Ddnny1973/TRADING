---
title: "¿Sirve el historial? APIs que faltan y seguimiento diario (2026-12-23)"
type: analisis
status: seguimiento en marcha — endpoint pendiente de despliegue
started: 2026-12-23
updated: 2026-12-23
related: ["05-arranque-capital-real-100usd.md", "06-backtester.md"]
---

# Historial, APIs y seguimiento diario

> Análisis cuantitativo del sistema, no asesoría de inversión. Trabajo hecho en la sesión
> «PC1 - Bot monetización y efectividad» (`local_d3476b6c-8edd-4cc7-96cf-96328790582b`).

## 1. ¿Es útil el historial?

**Para operar y detectar fallas, sí. Para decidir dinero real, no: no demuestra ventaja.**

Binance reporta **+12,35 USD netos en 28 días** (hasta el 2026-12-23 12:00 UTC), que parece un
12 % sobre 100. No se sostiene al desarmarlo:

| Resultado en vivo desde el 2026-10-27 (bot, re-centrados unidos en una sola operación) | Operaciones | Suma USD | t |
|---|---|---|---|
| Ventana A2 (hasta el 27-nov) | 17 | −1,69 | −0,22 |
| Periodo nuevo (27-nov → 23-dic), sin ENA | 16 | +6,37 | 0,74 |
| **Todo** | **33** | **+4,68** | **0,41** |
| Todo, sin la mejor operación | 32 | −0,58 | |

- El intervalo de 95 % del total va de −16 a +28 USD: no se distingue de cero. Se suele pedir
  t ≥ 2; con esta media y dispersión harían falta unas 780 operaciones (años).
- **Unos 4,2 USD de los 12,35 no son del bot**: son una posición de ENA sin dueño (§2).
- Ganan 11 de 33 operaciones. Con SL 1 / TP 3 el punto de equilibrio es ≈ 25 %, más los
  stops que se pasan de 1 USD.

### Mismos grids con precios reales

Se repitieron las 34 operaciones reales (mismo par, rango, cantidad y hora) en el simulador,
con velas del demo y de mainnet:

| Precios | `touch` | `through` | t |
|---|---|---|---|
| Demo | −2,5 | −3,1 | ≈ −0,3 |
| **Mainnet** | **−5,3** | **−5,8** | **≈ −0,6** |

Con precios reales el resultado también es cercano a cero, algo peor. Diferencia visible: el
SOL del 27-oct gana +2,4 con velas demo y pierde −1,1 a −1,3 con las de mainnet. El simulador
no reproduce la cadena de SOL de diciembre (en vivo +5,26; simulada −0,6 a −1,0 en demo): los
re-centrados son sensibles al minuto y pesan mucho en la suma.

### Backtest del periodo nuevo

El backtester estándar en mainnet, del 11-nov al 23-dic (42 días, 40 símbolos, elige sus propios
pares), da **+1,1 USD (+0,8 %/mes)**, igual en `through` y `touch`: cosecha +43,8, arrastre −42,7,
28 grids y drawdown de 7,8 USD. El patrón de los 180 días anteriores se repite: lo cosechado y lo
perdido en los cierres casi se cancelan.

### Qué parte del historial sirve

| Tramo | Uso |
|---|---|
| Antes del 2026-10-27 (56 cierres, balance ≈ 5.000, BTC/ETH) | Depurar. No predice el perfil de 100 USD |
| Desde el 2026-10-27 (perfil A2) | Vigilar operación y contrastar el simulador |
| Velas de mainnet de varios años | Única base con muestra suficiente para buscar ventaja |

## 2. Qué está pasando ahora

- **El bot está parado.** El kill-switch saltó el 2026-12-23 10:31 UTC (−3,06 en el día, tope
  −3,00). No se rearma solo: `/reanudar` en Telegram. **Hacerlo después de las 00:00 UTC
  (19:00 Bogotá)**: el tope mira los cierres del día UTC, así que antes saltaría otra vez con
  el primer ciclo.
- **SKYAI: cuatro grids seguidos en 13 h, −4,1 USD** (−4,22 en Binance). Tras cada stop, el
  relanzamiento volvió a elegir el mismo par. No existe enfriamiento por símbolo.
- **ENA: grid `982a386d` cancelado sin cierre registrado.** Último snapshot 2026-12-05 02:01
  UTC, con 260 ENA largos según sus órdenes. Es compatible con la falla ya descrita en el doc
  06 §4 (un re-centrado que falla deja la posición sin dueño); el motivo exacto está solo en el
  log del servidor. La posición siguió abierta hasta el 8–9 dic y se cerró con +4,26 (comisión
  de orden a mercado; no consta quién la cerró). Salió bien por suerte: estuvo ≈ 4 días sin stop.
- **Residuales:** hubo 4 alertas nuevas (USELESS, SKYAI ×2, FRAX). Todo el no realizado de la
  cuenta (+16,1) lo explica el corto de ETH del 4-nov, así que parecen lecturas tomadas antes
  de que Binance actualizara la posición. Se confirma con el endpoint del §3.
- **Orden sin seguimiento `4227030149` (SOL, grid `cbe30f71`), vista el 19-dic.** Ese grid ya
  cerró; si la orden sigue viva en Binance es una zombi que puede abrir una posición sin dueño.
  No se puede comprobar hasta desplegar el endpoint del §3.
- **Aviso "GRID CERRADO" y relanzamiento (PR 33): verificados** en el cierre de SKYAI del
  2026-12-23 07:56 UTC. El aviso muestra "PnL Total: N/A".
- **Con el kill-switch activo, WF1 se relanza cada 15 min** y manda un error por Telegram al
  chat de respaldo `1060878323`, que **no es el del dueño**, además de gastar llamadas al LLM. (Desde el 2026-12-24 el chat de
  respaldo es el de Daniel.)

## 3. APIs: qué hay y qué falta

Ya disponibles: salud, kill-switch, grids y su PnL, resultado de Binance por periodo, datos del
dashboard, parámetros automáticos, ejecuciones de n8n y Postgres (solo lectura).

| # | Falta | Para qué | Estado |
|---|---|---|---|
| 1 | `GET /account/exposure`: posiciones y órdenes reales, con marca de huérfanas | Saber si hay algo abierto sin vigilancia | ✅ Desplegado el 2026-12-23 (v1.19.0) |
| 2 | `GET /errors`: últimos errores de Binance (código y texto) | Hoy exige entrar al servidor | Pendiente |
| 3 | `GET /grids/closures`: cierres con motivo de falla | `failure_reason` solo está en SQLite | Pendiente |
| 4 | `GET /account/trades`: ejecuciones con comisión y maker/taker | Medir costo real y saber quién cerró qué | Pendiente |
| 5 | Credencial de solo lectura para el agente | La actual también permite POST/DELETE | Aplazada por decisión del dueño: en fase demo se mantiene el acceso actual; revisar antes de usar dinero real |
| 6 | Acciones (reanudar, cerrar huérfana) con aprobación por Telegram | El agente propone, el dueño aprueba con un botón | Pendiente |

**Límite que se mantiene:** el agente no opera, no cancela ni cierra posiciones. El bot opera
con sus reglas y las acciones manuales las aprueba el dueño.

## 4. Seguimiento diario

`python scripts/seguimiento_diario.py` (solo GET) resume resultado a 1/7/28 días, grids
abiertos, cierres, exposición y alertas: kill-switch, varios stops del mismo par, grids sin
cierre registrado y posiciones huérfanas. Una tarea programada de Claude en PC1
(`seguimiento-diario-trading`) lo corre a las 8:10 y explica las alertas; requiere el PC
encendido y la app abierta.

## 5. Orden propuesto

1. **Que no pierda por fallas:** re-centrado fallido que deja posición sin dueño, cierre de
   respaldo cuando Binance rechaza `reduceOnly`, y WF1 callado con kill-switch activo.
2. **Enfriamiento por símbolo tras un stop**, probado antes en el backtester con criterios
   fijados de antemano. SKYAI es una anécdota, no evidencia.
3. **Buscar ventaja con años de velas de mainnet**, no con semanas de demo. Queda sin probar la
   reversión tras cascadas de liquidación.
4. Dinero real solo si algo pasa los criterios del doc 05 §9. **Hoy nada los pasa.**

## 6. Avance del 2026-12-23

- **Exposición real:** una posición huérfana (corto ETH −0,02, no realizado +16,0) y
  ninguna de USELESS, SKYAI ni FRAX: esas alertas de residual no dejaron posición.
- **Órdenes zombis:** 5 en la primera lectura y 4 un minuto después: BTC a 82.387,
  ETH a 2.421 y 2.410, y SOL a 104,46 (`4227030149`). Son compras límite MUY por encima
  del mercado (BTC 47.354, ETH 1.524, SOL 59) vivas desde el 19-oct. Una orden real así se
  ejecutaría al instante; parecen registros atascados del demo.
- **Punto 1 (fallas):** corregido en `fix/cierres-sin-huerfanas-20261223`.
- **Punto 2 (pausa por par):** no pasa, ver `11-pausa-por-par-tras-perdida.md`.
- **Punto 3 (rebote tras caídas):** no pasa, ver `12-rebote-tras-caidas.md`.
