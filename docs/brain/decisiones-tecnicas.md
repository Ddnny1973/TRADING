---
title: "Decisiones técnicas y alcance de la fase actual"
type: decision
app: trading-grid-bot
repo: TRADING
tags: [decisiones, ia, alcance]
related:
  - "[[_index]]"
  - "[[n8n-sync-y-gotchas]]"
updated: 2026-12-24
owner: dueño del repo
---

# Decisiones técnicas

## Proveedor de IA: NVIDIA NIM / DeepSeek (migrado desde Gemini el 2026-07-08)

**Historial**: originalmente Workflow 1 usaba HTTP Request directo a
`generativelanguage.googleapis.com` (Gemini, `models/gemini-2.5-flash`, con
`responseSchema` para forzar JSON estructurado). El 2026-07-08 (commit
`84bb169`) se migró al nodo nativo `openAi` de n8n apuntando a **NVIDIA NIM**
(credential `DeepSeek`, id `THcslCwcwDaKT3tD`), modelo `deepseek-ai/deepseek-v4-pro`.

**2026-08-14 (commit `95e7a2e`)**: NVIDIA NIM retiró `deepseek-v4-pro` →
migrado a `deepseek-ai/deepseek-v4-flash-0731` (modelo vigente hoy). Si
vuelve a fallar con "model not found"/deprecation, revisar el catálogo de
modelos disponibles en NVIDIA NIM antes de asumir que es un bug del workflow.

**2026-10-03**: `deepseek-v4-flash-0731` también fue retirado (HTTP **410** en el
nodo "Gemini: AI Decision", sin cuerpo). WF1 falló en cada corrida: WF2 mostraba
"Sin grids en ejecución" y el watchdog T12 relanzaba WF1 cada 15 min sin éxito.
Migrado a `deepseek-ai/deepseek-v4.1-flash` (nodo "OpenAI Chat Model1", mismo
credential `DeepSeek`); primera ejecución posterior en `success`. Cómo
diagnosticarlo: `search_workflow_executions` + `get_workflow_execution`
(`includeData: true`) por el MCP de n8n. Para ver el catálogo vigente de NVIDIA:
`GET https://integrate.api.nvidia.com/v1/models` (público). Es la segunda vez en
~2 meses que un modelo desaparece y deja al bot sin operar, lo que refuerza
T13 paso 2 (sacar el LLM del camino crítico).

**2026-10-13 (en la UI, sin commit):** producción pasó a `gpt-4o-mini` con la
credencial `OpenAi ddnny73`. El repo lo recogió el 2026-10-26 (A3). Desde A3
el LLM ya no decide: si su modelo desaparece, solo llega un aviso por Telegram.

Se loguea a Postgres (`public.metricas_personalizadas`) el consumo de
tokens de cada ejecución. Nota heredada de la época Gemini: si se vuelve a
usar un modelo con "thinking"/razonamiento visible, capturar también esos
tokens en el detalle (con Gemini 2.5, `thoughtsTokenCount` era más de la
mitad del costo total — no medirlo subestima el gasto real).

## Fix: `isExecuted` en referencias a `WF-Trigger-Externo` (2026-08-14, commit `9ba1c9d`)

Workflow 1 puede correr por **schedule** (cron) o por **trigger externo**
(llamado desde otro workflow/WF3). Las expresiones que leían
`$('WF-Trigger-Externo').item.json...` fallaban en runs por schedule porque
ese nodo nunca se ejecuta en ese camino. Fix: envolver esas referencias con
`$if($('WF-Trigger-Externo').isExecuted, <valor real>, <default>)` en todos
los nodos que arman `chatId`/`balance`/`symbol` y en las notificaciones de
Telegram (default de `chatId` cuando no hay trigger externo: `1561962049`, el
chat de Daniel, desde el 2026-12-24; antes era `1060878323`).
Aplica el mismo patrón si se agregan nuevos triggers de entrada a WF1 en el
futuro — cualquier expresión que dependa de un nodo trigger opcional debe
chequear `isExecuted` primero.

**2026-10-28: `isExecuted` no basta.** WF2 también dispara WF1 ("Execute WF1:
Relanzar grid" / watchdog) por `WF-Trigger-Externo`, pero pasa su propio item,
sin `chatId`. El nodo sí se ejecutó, así que el `$if` devolvía `undefined` y
Telegram fallaba con `Bad Request: chat_id is empty`. Pasó con el grid de ZEC
(26-oct 18:55): el grid se creó, pero la ejecución terminó en error y se
perdieron el aviso y el registro de la opinión del LLM en
`bot_health_events`. Fix en los 5 nodos Telegram de WF1:
`($('WF-Trigger-Externo').isExecuted && $('WF-Trigger-Externo').item.json.chatId) || '1561962049'`,
más `onError: continueRegularOutput` para que un aviso caído no corte el resto
de la ejecución. Regla: el default debe cubrir "trigger no ejecutado" **y**
"trigger ejecutado sin el campo".

## Tope de seguridad: `gridCount` vs `levels`

En "Parse AI Decision" (Workflow 1) se aplica
`gridCount = Math.min(IA_gridCount, Config.levels)` para que la IA nunca
pueda pedir más grids de los configurados como máximo. Documentado también
en [docs/50-WORKFLOWS/02-workflow1.md](../50-WORKFLOWS/02-workflow1.md).
**Pendiente**: el system prompt de la IA no sabe de este tope — razona sobre
un `gridCount` que puede ser recortado después sin que ella lo sepa.

## Alcance de la fase actual (ACTUALIZADO 2026-08-31)

⚠️ **Esta sección decía lo contrario hasta el 2026-08-31.** El alcance anterior
era "llegar a un deployment funcional de los workflows n8n, sin optimizar
todavía la estrategia/rentabilidad". **Ese objetivo ya se cumplió.**

El alcance actual, declarado explícitamente por el dueño del repo, es que el
bot: (1) opere **7/24 sin quedarse sin operar**, (2) tome decisiones solo, y
(3) **principalmente, sea rentable**.

El diagnóstico del 2026-08-31 mostró que el bot **pierde ~8 USD** acumulados.
Optimizar la rentabilidad **sí es trabajo pendiente y urgente** — lo contrario
de lo que decía esta nota antes. El plan está en
`docs/analisis-bot/03-plan-mejoras-rentabilidad.md` (22 tareas con tablero de
estado) y el análisis de estrategia/portafolio en
`docs/analisis-bot/04-estrategia-y-portafolio.md`.

## Guardas de negocio implementadas en el backend

- Solo **1 grid RUNNING por símbolo** (guardia en `POST /api/v1/grids`,
  responde 400 "already exists" — no es un error real, n8n debe interpretarlo
  como "ya hay un grid activo").
- **`MAX_CONCURRENT_GRIDS = 4`** (era 2 hasta el 2026-08-31). Su 400 "Max
  concurrent grids" también es informativo, no un error.
- **Cap de inventario proporcional a `levels`** (2026-08-31): ver sección
  dedicada más abajo. Reemplaza al tope fijo de `3 × quantity_per_order`.
- **`stop_loss` / `take_profit` derivados del balance** (1 % / 3 %) en
  `auto_params` y propagados por WF1 — antes se enviaban siempre en `null`.
- `place_batch_orders()` (en
  [backend-python/app/services/binance_client.py](../../backend-python/app/services/binance_client.py))
  reintenta por **ítem** (no por batch completo) ante respuestas ambiguas de
  Binance (código -1007/-1021 dentro de un HTTP 200), confirmando vía
  `_get_order_by_client_id` antes de reencolar — evita duplicar órdenes ya
  colocadas exitosamente.

## WF1: 400 "Max concurrent grids" tratado como informativo (2026-08-16)

Con el tope `MAX_CONCURRENT_GRIDS=2` alcanzado, casi toda corrida de WF1
choca con el 400 "Max concurrent grids (2) reached" del `POST /api/v1/grids`
— flujo esperado, igual que el 400 "already exists" (guardas reales de BD).
El workflow lo trataba como error real y disparaba `Diagnose Grid Error`
(otra llamada LLM); ahí era donde explotaban los **504 Gateway Timeout de
NVIDIA NIM** (mensaje "Gateway timed out - perhaps try again later?",
~302s de respuesta). Fix en `Interpret Grid Result`: ese 400 ahora devuelve
`maxConcurrent:true` (rama informativa) y `Notify: Grid Launched` muestra un
mensaje distinto, saltando el Diagnose. No es "mejorar la estrategia": es
sanear el ruido de errores para poder medir la rentabilidad real (ver
[[analisis-bot-monitoreo]]).

## Dashboard web del bot (2026-08-02 → 2026-08-10)

Se agregó un dashboard de performance leyendo `postgres-trading` en vivo:
- `scripts/dashboard/export_data.py` + `scripts/dashboard/template.html`
  (2026-08-02): generador de HTML offline (corre localmente, exporta un
  snapshot estático).
- `GET /dashboard` + `GET /api/v1/dashboard/data` (2026-08-10, commit
  `d7f6c1a`): mismo template servido como parte del backend FastAPI, con
  datos en vivo vía el engine SQLAlchemy del backend
  (`backend-python/app/services/dashboard_data.py`). El template se movió a
  `backend-python/app/templates/dashboard.html` (fuente única, se hornea en
  la imagen Docker); `export_data.py` sigue existiendo para generar el HTML
  offline leyendo ese mismo template.
- Fix 2026-08-10 (`e4bc048`): casts idempotentes en `dashboard_data.py` para
  evitar doble-cast de columnas datetime (podía romper si se llamaba dos
  veces sobre el mismo objeto/fila).
- Endpoints documentados en [docs/api-endpoints.md](../api-endpoints.md).
- Fix 2026-08-16: `current` del dashboard (y `/estado` de WF3) contaba grids
  cerrados como RUNNING — `latest_snapshot` (`pnl_snapshots`, último snapshot
  por `grid_id`) incluía grids ya cerrados (p. ej. `9c3f822b` dejó un
  snapshot residual de 9 órdenes / +0.2077 USDT), inflando "Grids RUNNING",
  "Órdenes abiertas" y el PnL "vivo" con datos fantasma. Fix: `latest_snapshot`
  excluye grid_ids presentes en `historical_grid_logs` (`NOT EXISTS`) en
  `dashboard_data.py` y `scripts/dashboard/export_data.py`.

## Comando Telegram `/estado` en WF3 (2026-08-14, commit `56398f3`)

Nuevo comando en Workflow 3 que devuelve un resumen (grids activos, PnL,
actividad reciente del bot) directo por Telegram, sin tener que abrir el
dashboard web. Complementa `/lanzar` y `/monitorear` ya existentes.

## Línea de trabajo abierta (2026-07-30): monitoreo/analítica antes de pasar a dinero real

El usuario sigue en testnet (`BINANCE_TESTNET_URL` en `config.py`) a
propósito — la prioridad inmediata NO es explorar las otras 4 estrategias
del documento raíz `Estrategias de Trading Automatizado con n8n y
Binance.md` (eso queda pendiente de decidir con su compañera), sino poder
**medir objetivamente si Grid Trading es rentable** para decidir con datos
cuándo pasar a dinero real. Ver [[analisis-bot-monitoreo]] para el detalle
completo y el estado de avance (evita repetir esta exploración en sesiones
futuras).

## Período de gracia en check-close (2026-08-26)

**Problema**: los grids se cancelaban por `OUT_OF_RANGE` en el primer ciclo
de monitoreo (5 min después de creación). Con bounds ATR-based (multiplier
1.5-3.5x), un movimiento de precio mínimo en crypto provocaba cierre inmediato
sin que el grid tuviera oportunidad de llenar órdenes o completar ciclos.

**Solución**: `CHECK_CLOSE_GRACE_MINUTES = 30` en `config_auto_params.py`.
El check-close no evalúa `OUT_OF_RANGE` hasta que el grid tenga al menos 30
minutos de vida. Los demás triggers (`EXPIRED`, `MAX_POSITION`, `STOP_LOSS`,
`TAKE_PROFIT`) NO se ven afectados por la gracia — solo `OUT_OF_RANGE`.

**Archivo**: `app/services/grid_service.py`, método `close_grid_if_triggered`.
**Constante**: `CHECK_CLOSE_GRACE_MINUTES` en `app/config_auto_params.py`.

## Auto-close de posiciones residuales (2026-08-26)

**Problema**: después de cancelar un grid, a veces queda una posición residual
tiny (ej. 0.0009 BTC) por redondeo en el market close. El siguiente intento
de crear un NEUTRAL grid falla con "existing position != 0".

**Solución**: `create_grid` ahora intenta cerrar automáticamente cualquier
posición residual antes de crear el grid. Solo falla si el cierre no logra
limpiar la posición completamente.

**Archivo**: `app/services/grid_service.py`, create_grid method (~línea 155).

## El inventario deja de ser motivo de cierre (2026-08-31, commits `b315faf` + `5f9b5b0`)

Las tres decisiones más importantes tomadas tras el diagnóstico de
rentabilidad. Cambian el comportamiento operativo del bot, no solo su código.

**1. Un grid NEUTRAL puede (y debe) cargar inventario.** El guard de
`replenish_filled_orders()` usaba `tolerance = quantity_per_order * 0.05`, así
que tras el *primer* fill la posición ya valía 20× la tolerancia y la
reposición quedaba bloqueada de forma casi permanente — el motor quedaba
inerte. Ahora la tolerancia es
`_max_net_position_qty(grid) * REPLENISH_POSITION_TOLERANCE_RATIO` (0.80).

**2. Superar el cap pausa, no cierra — y la pausa es direccional.** El cap de
posición neta pasó de `MAX_NET_POSITION_LEVELS (3) × qty × 1.05` fijo a
`max(MAX_NET_POSITION_LEVELS, ceil(levels × MAX_NET_POSITION_RATIO)) × qty`,
es decir escala con el tamaño del grid. Al superarlo **solo se pausa la
reposición del lado que acumula**; la pata que descarga inventario se sigue
colocando, que es lo que permite que la posición vuelva sola a cero. El cierre
por `MAX_POSITION` queda como red de seguridad a `MAX_POSITION_HARD_MULTIPLE`
(2.0×) del cap.

> Detalle de implementación fácil de romper: en el bucle de
> `replenish_filled_orders()` el **lado de la orden se resuelve ANTES del claim
> atómico** (`UPDATE ... replenished = 1`). Si se invierte ese orden, una pata
> pausada quema su claim y no vuelve a reponerse nunca.

**3. El freno real pasa a ser el dinero, no el inventario.**
`auto_derive_params()` deriva `stop_loss` = 1 % y `take_profit` = 3 % del
balance (`GRID_STOP_LOSS_PCT_OF_BALANCE` / `GRID_TAKE_PROFIT_PCT_OF_BALANCE`).
Antes WF1 enviaba siempre `null` y por eso **nunca** hubo un cierre por SL/TP
en toda la historia del bot.

> Gotcha: `AutoParamsParamsV2` en `app/main.py` **debe declarar** los campos
> nuevos o FastAPI los filtra silenciosamente de la respuesta de
> `/auto-params`, y WF1 recibe `undefined`.

**Constantes**: todas en `app/config_auto_params.py`, salvo
`MAX_CONCURRENT_GRIDS` / `MAX_NET_POSITION_LEVELS` que viven en
`app/core/config.py`.

## T1: reportar la pausa de resposición (2026-09-02, rama `feat/rentabilidad-t1-t5-pnl-20260902`)

Al pausar la reposición por inventario, `replenish_filled_orders()` no distinguía
el caso de haber colocado órdenes del de haber quedado bloqueado: WF2 y el
dashboard veían el refresh "ok" y no había forma de saber que el grid estaba
parado por posición. Ahora devuelve (y `/refresh` propaga en cada llamada, no
solo cuando coloca) `replenish_status` (`ok` / `paused_position` / `skipped`) más
`replenish_placed`, `replenish_paused`, `replenish_blocked_side`,
`replenish_position_amt`, `replenish_tolerance`, `replenish_reason`. Con esto
WF2 puede notificar "reposición pausada" y el dashboard dejar rastro.

- `app/services/grid_service.py::replenish_filled_orders` → devuelve `Dict` con
  `replenish_*` (antes `bool`/sin rastro).
- `app/schemas/grid_schema.py::GridDetailResponse` → campos transient
  `replenish_*` junto a `refresh_status`.
- `app/main.py::/refresh` → propaga los `replenish_*` siempre.
- Tests: `tests/test_replenish_status.py` (4 tests, todos pasan).

## T5: restar el fee de salida al PnL no realizado (arreglar D8, 2026-09-02)

`calculate_grid_pnl` descuenta fees de las patas **realizadas** (compra+venta)
pero **no** del inventario sin cerrar, así que `total_pnl` era mayor que lo que
realmente quedará al cerrar la posición → el SL/TP (que dispara sobre
`total_pnl`) era demasiado optimista y el SL llegaba tarde. Ahora
`unrealized_pnl` resta `abs(net_position_qty) × current_price × fee_rate`
(`app/services/indicators.py` ~L193-196), y `get_grid_pnl` propaga el **maker
real** de `get_commission_rate` vía helper `_effective_fee_rate` (fallback
`0.0002`), en vez de hardcodear el default.

De paso se arreglaron 2 `TypeError` preexistentes en `tests/test_indicators.py`
(el helper `_order` comparaba `executed_qty` str), que hacían que los tests de
PnL nunca hubieran pasado; se añadió `test_calculate_grid_pnl_deducts_exit_fee_from_unrealized`.

## T2: RECENTER en vez de cerrar en OUT_OF_RANGE (2026-09-02, rama `feat/t2-recenter-t6-metrics-20260902`)

El cierre por `OUT_OF_RANGE` al mercado cristalizaba la pérdida en el peor
punto. Ahora, configurable vía `OUT_OF_RANGE_POLICY` ("CLOSE" | "RECENTER",
default RECENTER):

- **Gatillo con buffer anti-ruido:** no se dispara en el primer tick fuera del
  rango. Exige **salida decisiva** (`precio < lower − ATR×OUT_OF_RANGE_ATR_BUFFER
  = 0.5×ATR`, o el simétrico superior) **persistida** `OUT_OF_RANGE_STRIKES_TO_
  TRIGGER = 2` ciclos consecutivos de WF2 (persistido en la columna nueva
  `out_of_range_strikes` de `grids`; se resetea al volver a rango/con ruido). El
  comportamiento histórico (`OUT_OF_RANGE_POLICY = "CLOSE"`) sigue intacto como
  fallback.
- **`recenter_grid(grid_id)`:** cancela las órdenes abiertas **sin**
  `place_market_close`, conserva el inventario, marca el grid CANCELED, calcula
  la posición (`get_position`) y reconstruye vía
  `create_grid(parent_grid_id=..., recenter_count+1)` en modo LONG/SHORT/NEUTRAL
  según el inventario heredado (para que `create_grid` no cierre la posición).
  Registra en `grid_closures` un evento `trigger_condition="RECENTERED"` con la
  columna `parent_grid_id` apuntando al grid nuevo, lo que permite al dashboard
  encadenar la vida real de una operación. Tope `MAX_RECENTERS_PER_GRID = 2`; si
  `recenter_grid` falla o se supera, fallback a cierre `OUT_OF_RANGE`.
  `close_grid_if_triggered` devuelve `{"grid": <nuevo>, "triggered": "RECENTERED"}`.
- **API:** `POST /api/v1/grids/{grid_id}/recenter` (400 si no RUNNING, 404 si no
  existe). Frenos: `MAX_RECENTERS_PER_GRID` + stop-loss (T4).
- **Tests:** `tests/test_recenter.py` (6, pasan): salida decisiva con 1 strike no
  dispara; el 2º strike dispara RECENTER; volver a rango resetea el contador; por
  debajo del buffer ATR se trata como ruido; endpoint `/recenter` devuelve el grid
  nuevo.

## T6: métricas de dashboard que sí significan algo (2026-09-02, rama `feat/t2-recenter-t6-metrics-20260902`)

`dashboard_data.py` (+ espejo `scripts/dashboard/export_data.py`) y
`dashboard.html` añaden `closing_metrics`: **closure drag** agregado y por grid
(pérdida por cierre a mercado), **PnL por trigger_condition**, **tasa de grids
rentables** (`closed_pnl > 0` / total cerrados, reemplaza el win-rate de ciclos),
**grids con 0 ciclos** y **drawdown máximo** con fechas. Permite verificar si T2
(no liquidar) y T3 (no gatillar cierre) funcionaron de verdad.

**Fix de la curva de equity (2026-10-26, rama `fix/dashboard-equity-curve-20261026`):**
la curva agrupaba `pnl_snapshots` por `taken_at`, pero cada grid escribe su
snapshot con su propio timestamp (40.621 snapshots = 40.621 timestamps
distintos). Cada punto era **un solo grid**: la línea saltaba entre grids en
cada refresh (la "banda gruesa") y el **drawdown máximo salía de esa serie, o
sea era falso**. Ahora `build_equity_curve()` arma una serie horaria: cierres
acumulados (`historical_grid_logs`) + último PnL de cada grid abierto
(arrastrado hasta que cierra). Un grid terminado sin cierre (re-centrado antes de
A1a) sale tras su último snapshot, igual que en `strategy_pnl`, así que la curva
termina en el mismo valor que esa tarjeta. El gráfico usa eje X proporcional al
tiempo, dibuja aparte la línea de solo cierres y muestra el valor al pasar el
mouse (antes había un `<circle>` por snapshot). `scripts/dashboard/export_data.py`
(offline) no se cambió. Tests: `tests/test_dashboard_equity.py` (8).

## T10: relanzar WF1 al cerrar un grid (2026-09-03, rama `feat/continuidad-t10-t12-20260903`)

> ⚠️ **Actualización 2026-11-27:** en producción el relanzamiento no se ejecuta porque
> el aviso previo falla; ver «Bug del aviso "GRID CERRADO"…» al final de este archivo.

WF2 (`workflow2-monitor.json`), rama `IF: Grid closed? = true`:
`Notify: Grid Closed → Execute WF1: Relanzar grid → Wait`. El nodo
`executeWorkflow` v1.2 apunta a WF1 (`yggk1wajL1tsmABi`) con
`waitForSubWorkflow: false` (async, no bloquea el ciclo de monitoreo). Como WF1
es idempotente (400 "already exists"/"Max concurrent grids" = informativo), el
relanzado es seguro aunque WF1 ya tuviera cupo. Cierra el hueco
cierre→nuevo grid de "hasta 4 h" a **≤ 5 min**.

## T12: watchdog de "bot inactivo" (2026-09-03, rama `feat/continuidad-t10-t12-20260903`)

WF2, rama "No Running Grids": contador `noGridsCount` en
`$getWorkflowStaticData('global')`. 3 ciclos consecutivos (15 min, a 5 min/ciclo)
con 0 grids → `fire=true` y se resetea → alerta Telegram
"⚠️ Bot sin grids 15 min" + `Execute WF1: Relanzar watchdog`. La rama true de
`IF: Hay grids running?` lleva `Watchdog: reset contador` (`noGridsCount = 0` y
`return $input.all()` para no alterar el batch de grids → **importante: el reset
no debe reemplazar los items del grid**). Mantiene el aviso informativo "Sin
grids en ejecución".

## T8: tablas de salud `bot_executions` / `bot_health_events` (2026-09-03, rama `feat/t8-health-tables-20260903`)

`backend-python/app/database/migration_003_health_tables.sql` define dos tablas
en `postgres-trading` (el Postgres de analítica del backend, NO el de n8n):

- **`bot_executions`** — una fila por ejecución de WF1/WF2: `workflow_id`,
  `status` ('success'|'error'), `trigger_source`, `started_at`, `finished_at`,
  `duration_ms`, `error_message`. Da uptime real del orquestador y tasa de error
  por workflow.
- **`bot_health_events`** — incidentes de negocio con `event_type` tipado:
  `RECONCILIATION_FAILED`, `AUTO_CANCEL`, `REPLENISH_PAUSED`, `RECENTERED` (T2);
  con `severity` ('info'|'warning'|'critical'), `grid_id`, `symbol`,
  `details JSONB`, `occurred_at`.

**Estado:** T8 = solo el script de migración (el dueño del repo lo ejecuta; el
agente no tiene acceso a Postgres). **Aplicado en prod (2026-09-06)**:
`bot_health_events` ya recibe eventos en vivo vía el endpoint de T13 y
`_log_bot_health_event` (T17). La escritura real de `bot_executions` desde
WF1/WF2 es un follow-up posterior, no parte de T8. Uso previsto: dashboard de
uptime (T6 ya muestra drag/drawdown; uptime real quedó pendiente de
`bot_executions`).

## T13: puerta determinista + WF1 logging (2026-09-03, ramas `feat/t13-puerta-determinista-20260903` + `feat/t13-wf1-logging-20260903`)

El LLM de WF1 decidió `launch:true` en el 100 % de las ejecuciones históricas y
sus criterios son todos deterministas y computables en el backend. T13 paso 1
(instrumentación) consta de dos partes, ambas completas:

**Parte A — puerta determinista en `/auto-params`** (commit `ed49228`):
`/auto-params` devuelve ahora `veto_reasons: []`, espejo de los 4 criterios del
prompt del LLM:

1. `ER > 0.35` — mercado en tendencia (ya está en `ER_MAX_TRADEABLE = 0.35`).
2. `leverage > 5x` con `ATR% > 2%` — helper puro `derive_leverage_atr_veto()`;
   con la config actual el leverage topea en 5x, así que no se disparará en la
   práctica (se mantiene como espejo fiel para comparar contra el LLM).
3. `top_3` vacío — se enruta por `symbol_selection` en modo auto.
4. `candidatos < 5` — `selection["candidates_passed_filters"] < 5` en modo auto.

**Decisión clave:** durante el periodo de observación `veto_reasons` = solo
instrumentación; NO fuerza `grid_viable=False`, para no cambiar el comportamiento
mientras se junta la comparación LLM-vs-determinista.

**Parte B — WF1 logging en Postgres** (commit `4029423`):
WF1 tiene 2 nodos nuevos entre "Parse AI Decision" e "IF: Launch = true?":
- **"Log: veto vs LLM"** (Code v2): extrae `veto_reasons` de auto-params, compara
  con `launch` del LLM, clasifica alineamiento (BOTH_GO, BOTH_VETO,
  LLM_GO_BUT_DETERMINISTIC_VETO, DETERMINISTIC_GO_BUT_LLAM_VETO).
- **"Log Decision to Postgres"** (HTTP Request): POST a
  `POST /api/v1/bot-health-events` con evento `DETERMINISTIC_VS_LLM_DECISION`.
- Endpoint nuevo en `main.py` (inserta en `bot_health_events` via Postgres).

`CODE_VERSION` → `v1.10.1-t13-wf1-logging`. Tests: `tests/test_auto_params_veto.py`
(solo `py_compile` verificado — el `.venv` de Python 3.14 no instala las deps
pinneadas).

**Pendiente: paso 2** — tras 2–4 semanas de datos en `bot_health_events`, si el
LLM nunca discrepa (o discrepa peor), degradarlo a solo-notificación y quitarlo
del camino crítico.

**Evidencia para el paso 2 (2026-10-25, vía MCP `n8n-db`):** 195 eventos
`DETERMINISTIC_VS_LLM_DECISION` entre 2026-09-05 y 2026-10-25 → **195/195
`BOTH_GO`**. El LLM nunca vetó ni discrepó de la puerta determinista. El
criterio del paso 2 se cumple. Ojo: `details` se guarda como *string* JSON
dentro de `jsonb` (consultar con `(details#>>'{}')::jsonb->>'alignment'`), y
`llm_reasoning` llega con mojibake (tildes rotas) desde WF1.

**Paso 2 aplicado (2026-10-26, A3, rama `feat/a2-a3-microcapital-llm-notify-20261026`):**
el nodo **"Decisión determinista (T13)"** decide (`launch = veto_reasons.length === 0`)
y alimenta "IF: Launch = true?". Desde "IF: Grid Viable?" sale una segunda rama,
**debajo** en el lienzo (con `executionOrder: v1` se ejecuta después):
Build → LLM → Parse → Log veto vs LLM → Log Decision to Postgres → "IF: LLM
discrepa?" → Telegram "Notify: LLM discrepa". El nodo LLM y "Diagnose Grid
Error" tienen `onError: continueRegularOutput`: un modelo retirado ya **no**
deja al bot sin grids, solo genera un aviso (alineamiento
`DETERMINISTIC_GO_BUT_LLAM_VETO` con `llm_reasoning = "AI error..."`).

⚠️ **Deriva repo ↔ producción encontrada (2026-10-26):** el 2026-10-13 alguien
editó WF1 en la UI de n8n: modelo `gpt-4o-mini` con la credencial `OpenAi
ddnny73` (no DeepSeek/NVIDIA), `retryOnFail` en el LLM, y el "IF: Launch"
evaluaba `$json.ok` (la respuesta del log a Postgres), no la decisión del LLM.
El JSON del repo seguía con `deepseek-v4.1-flash`. A3 partió de la versión de
producción. **Antes de editar un workflow, comparar el JSON del repo con
`get_workflow_details` del MCP de n8n**: el sync de CI sobrescribe lo que haya
en producción.

## A2: perfil microcapital en el demo (2026-10-26, rama `feat/a2-a3-microcapital-llm-notify-20261026`)

El demo opera ~4.600 USD, pero la cuenta real arrancaría con 100: lo que gana el
demo no predice lo que ganaría la real. Settings nuevos (defaults = perfil
histórico; `docker-compose.yml` activa el microcapital y se pueden cambiar en el
`.env` raíz):

| Variable | Compose | Efecto |
|---|---|---|
| `BALANCE_CAP_USDT` | 100 | `capped_balance()` = `min(balance, tope)`. Lo usan `/auto-params` (selección de par, tamaño, SL/TP) y el kill-switch. `0` lo apaga |
| `MAX_CONCURRENT_GRIDS` | 2 | Tope de grids RUNNING |
| `MAX_RISK_PCT` | 0,25 | Margen máximo por grid (antes fijo en 0,15). Con 0,15 y 100 USD casi ningún par pasaba |
| `MIN_NOTIONAL_FROM_MAINNET` | true | `fetch_min_notional` usa `max(testnet, mainnet)`; mainnet sale de `pair_selector.mainnet_min_notionals()` (cache 15 min). Si mainnet falla, se sigue con testnet |

Lo que **no** cambia: `pnl_snapshots.account_balance` sigue guardando el
`availableBalance` real (~4.600), así que el ROI del dashboard se calcula sobre
esa base. Para el criterio de la §9 del doc 05 (ROI ≥ 2 %/mes) medir sobre 100.
El SL (1 %) y el kill-switch (3 %) escalan con el balance limitado: 1 y 3 USD.

`CODE_VERSION` → `v1.18.0-a2-microcapital`. Tests: `tests/test_a2_microcapital.py` (8).

## A1a + A1b: contabilidad de re-centrados y resultado real desde Binance (2026-10-25, rama `feat/a1-recenter-dashboard-income-20261025`)

Origen: la línea base del 2026-10-25 (`docs/analisis-bot/05` §10) encontró que
el dashboard mostraba 48 grids "RUNNING" cuando solo había 4, y que el
`strategy_pnl` no era fiable.

**A1a — dos errores contables en la cadena de re-centrado (T2):**

1. `recenter_grid()` marcaba el padre CANCELED en SQLite pero **no escribía
   `historical_grid_logs`** y dejaba `total_pnl = "0"` en `grid_closures`. El
   dashboard tomaba su último `pnl_snapshot` como PnL vivo para siempre, y la
   pérdida o ganancia del inventario desaparecía de `_daily_closed_pnl_usdt`
   (kill-switch).
2. **El hijo no tenía costo base del inventario heredado.**
   `calculate_grid_pnl` solo ve las órdenes del grid, así que las ventas que
   descargan lo heredado se contaban como un short nuevo valorado contra el
   precio actual. Padre + hijo quedaba desviado en `Q × (P_recentrado − P_actual)`.

Fix: `recenter_grid` marca el padre a mercado **antes** de cancelar
(`get_grid_pnl`) y registra ese `total_pnl` en `grid_closures` y en
`historical_grid_logs` (trigger `RECENTERED`). El hijo recibe
`inherited_qty`/`inherited_price` (columnas nuevas en `grids`, auto-migradas), y
`GridService._orders_for_pnl()` inserta una orden sintética con ese costo antes
de `calculate_grid_pnl`. Error residual: una fee maker (~0,02 %) sobre el
nocional heredado. Efecto colateral buscado: `_daily_closed_pnl_usdt` ahora ve
la pérdida marcada de un re-centrado (antes era 0), así que el kill-switch es
más fiel. El dashboard solo cuenta como vivo el snapshot de grids RUNNING en
SQLite (`split_live_snapshots`). Los huérfanos históricos se exponen como
`unlogged_terminal_*` y **no** se suman a `strategy_pnl`. No se rellenó la
historia: esos 48 grids se contabilizaron sin costo base heredado, así que su
cifra no es reconstruible desde el bot. La verdad histórica sale de A1b.
`scripts/dashboard/export_data.py` (offline, sin SQLite) conserva el
comportamiento anterior.

**A1b — `GET /api/v1/account/income-summary?days=N`** (`app/services/account_summary.py`):
suma `REALIZED_PNL + COMMISSION + FUNDING_FEE` de `/fapi/v1/income` (paginado,
≤ 90 días) y le agrega `totalUnrealizedProfit` de `/fapi/v2/account`
(`get_account_info()`, nuevo). Las transferencias se reportan aparte. Es la
cifra neta que **no depende de la contabilidad del bot**: usarla como verdad
para el criterio de la Fase A. `funding_resumen.py` reutiliza
`fetch_all_income`.

`CODE_VERSION` → `v1.17.0-a1-recenter-income`. Tests:
`tests/test_a1_recenter_accounting.py` (6) y `tests/test_account_summary.py`
(4). Suite local: 139/139 con dependencias recientes en Python 3.14; CI usa las
versiones fijadas.

## Higiene de ramas y convención de merge (2026-10-03)

El repo se mergea **por squash** (PRs #5 en adelante). Consecuencias:

- `git branch -d` dice "not fully merged" aunque la rama ya esté en `main`
  (el squash crea un commit nuevo). Para decidir si es seguro borrarla, no
  fiarse de `--merged`: comparar el asunto del commit contra `git log main`
  (el squash conserva el título y añade `(#N)`) o el contenido de los archivos
  tocados contra `main`.
- Una rama local cuyo upstream sale como `[gone]` ya se borró en el origen
  (PR mergeado + "delete branch"): revisar y borrar con `git branch -D`.
- 2026-10-03: se limpiaron 10 ramas locales ya integradas; el origen quedó
  solo con `main`. Los workflows reescriben producción al mergear a `main`
  (`n8n-sync.yml`), por eso todo cambio de `n8n-workflows/*.json` va por rama
  + PR. Los cambios solo de `docs/**` y `*.md` no despliegan nada y el dueño
  autorizó commitearlos directo a `main` cuando son actualizaciones del cerebro.
- Un cambio hecho a mano en n8n (como el del modelo del LLM) debe reflejarse en
  el JSON del repo en el mismo día; ver [[n8n-sync-y-gotchas]].

## Estado de la suite de tests

> **Actualización 2026-09-05 (T18)**: la suite ya no tiene fallos. Se creó
> `.github/workflows/tests.yml` (push a `main` + PRs, pytest Python 3.11) y
> `deploy.yml` ahora corre `test` y despliega solo con `needs: test`
> (PRs #13/#14/#15). Al activar CI aparecieron **28 fallos preexistentes**
> (74/102 pasaban), todos en `tests/`; se repararon las 6 causas raíz:
> mocks faltantes en `conftest` (`set_leverage`, `cancel_all_open_orders`,
> `get_account_balance`), `get_commission_rate` con formato normalizado
> `maker`/`taker`, fills con `executed_qty`+`avg_fill_price` (T5), fixtures
> `memory_db` con schema/`row_factory` reales, y asserts desactualizados
> (`_log_grid_closure` `query`+`add`, `selected` de `/auto-params`,
> `cancelAllOpenOrders` en lote, `min_notional` 50). **Resultado: 102/102
> tests en verde.** El baseline de comparación ya no aplica: esperar 0 fallos
> en CI.

Antes de T18 (histórico): `pytest` en `backend-python/` tenía **21 fallos
preexistentes** en `main` (verificado con un worktree limpio en `5a4209a`,
antes de cualquier cambio de esa sesión). Sin CI, nadie se enteraba.

> Nota 2026-09-02: al corregir los 2 `TypeError` de `tests/test_indicators.py`
> (T5), el baseline bajó 19 en la rama, pero en `main` seguía en 21; con
> T2+T6 encima la suite era **61 passed / 19 failed**.

Entorno local: `pip install -r requirements.txt` falla en Windows por
`psycopg2-binary` (no hay `pg_config`). Instalar el resto de paquetes a mano;
los tests saltan Postgres igualmente. Hoy el feedback real es GitHub Actions.

## T14: backoff y reconstrucción de estado en reconciliación de refresh (2026-09-03, rama `feat/t14-reconciliation-20260903`)

D7: el 15 % de los cierres eran `RECONCILIATION_FAILED` — grids que morían por
no poder sincronizarse con Binance (incidencia transitoria de red entre dos
servidores). Cambios (solo backend Python, sin tocar workflows vivos):

- `_MAX_REFRESH_FAILURES` 3 → 6 (`grid_service.py:36`): ventana de auto-cancel
  de ~15 min a ~30 min (WF2 poll cada 5 min).
- `_handle_refresh_failure`: antes de auto-cancelar, intenta reconstruir el
  estado desde `GET /fapi/v1/allOrders` (nuevo `binance_client.get_all_orders()`).
  Si la reconstrucción resuelve todas las órdenes no confirmadas, el grid
  sobrevive (`refresh_status='reconstructed'`); solo si falla se auto-cancela.
- `cancel_grid()` acepta y guarda `failure_reason` en `grid_closures` — nueva
  columna `failure_reason` (migration_004 + CREATE TABLE actualizado) para
  conocer el motivo concreto de cada cierre, no solo `trigger_condition`.
- - ⚠️ **Operacional:** la columna `failure_reason` requiere correr
  `migration_004_add_failure_reason.sql` UNA VEZ contra el `grid_trading.db`
  existente (CREATE TABLE IF NOT EXISTS no altera tablas ya existentes). Es un
  simple `ALTER TABLE ... ADD COLUMN`.
- `CODE_VERSION` → `v1.11.0-t14-reconciliation`.

## T16: lock por grid serializa refresh+replenish (2026-09-03, rama `feat/t16-refresh-lock-20260903`)

D12: WF2 corre por cron cada 5 min **y** on-demand vía `/monitorear`, así que
dos ciclos pueden solaparse sobre el mismo grid y corromper estado SQLite
(carrera refresh+replenish). La idea original de activar "una sola instancia
concurrente" en n8n **NO aplica en Community Edition**: no existe esa opción
por workflow; el único control de concurrencia es global
(`N8N_CONCURRENCY_PRODUCTION_LIMIT=1`), que afectaría a WF1/WF2/WF3 a la vez.

**Decisión:** resolver la serialización en el **backend**, donde está la
sección crítica real:

- `GridService.get_refresh_lock(grid_id)`: `asyncio.Lock` **por grid** (dict
  `_refresh_locks`). Grids distintos → locks distintos, nunca se bloquean entre sí.
- `POST /api/v1/grids/{grid_id}/refresh` (`main.py`): `refresh_order_status()` +
  `replenish_filled_orders()` envueltos en el lock del grid.
- `cancel_grid()` descarta el lock al quedar el grid terminal (solo si no está
  locked; IDs UUID → no colisionan).
- Tests: `tests/test_refresh_lock.py`.
- `CODE_VERSION` → `v1.12.0-t16-refresh-lock`.

## T15: kill-switch global + tope de drawdown diario (2026-09-03, rama `feat/t15-kill-switch-20260903`)

D9: no existía un freno global. Antes de dinero real es obligatorio poder
parar el bot entero y limitar la pérdida diaria agregada. Diseño:

- **Persistencia** en SQLite (tabla `system_state`, key/value/updated_at):
  un flag en memoria moriría con un restart del backend y desactivaría el
  freno justo cuando más falta. `migration_005_add_system_state.sql` es
  idempotente (CREATE TABLE IF NOT EXISTS) y `init_sqlite_tables()` la crea
  sola en el boot — no requiere paso manual obligatorio, a diferencia de
  migration_004 (ALTER TABLE).
- **ENGAGE manual** (`POST /api/v1/kill-switch {action: engage}`): persiste
  estado + cierra todos los grids RUNNING (`trigger_condition=KILL_SWITCH`,
  `failure_reason` con el motivo) y reporta cuáles se cerraron.
- **ENGAGE automático** (`check_daily_drawdown`): PnL del día = cierres de
  `grid_closures` (UTC, `date(closed_at)=date('now')`) + PnL no realizado de
  grids RUNNING; si `< −MAX_DAILY_DRAWDOWN_PCT × balance USDT`, ENGAGE.
  Corre al inicio de **cada `/refresh`** (y vía `POST /kill-switch/check`),
  así no hay que tocar WF2. Idempotente: si ya está activo, no hace nada.
  Errores se loguean y no lanzan (best-effort): un fallo del balance no debe
  romper el flujo normal de refresco.
- **Guard en `create_grid`**: si el kill-switch está activo, `ValueError`
  (400). ⚠️ También bloquea **re-centrados** (`recenter_grid` re-crea vía
  `create_grid`): si un ENGAGE pilla un recenter in-flight, el grid queda
  CANCELED con la posición a la vista (inventario sin pérdida, revisable en
  Binance) — aceptado como trade-off de seguridad.
- **WF3**: `/pausar` (engage) y `/reanudar` (disarm) — Reescrito **en vivo**
  en producción al mergear (#11). Patrón de body de los nodos HTTP =
  `bodyParameters` (idéntico al nodo "Log Decision to Postgres" de WF1).
  Backup del WF tocado → `backup-workflow3-*.json` (ignorado por git).
- `/health` expone el estado del kill-switch (para ojos humanos y monitoreo).
- `CODE_VERSION` → `v1.13.0-t15-kill-switch`.

## T22: el funding NO es material — no se incorpora al pipeline (2026-09-06)
Cierre de la pregunta "¿el funding se come el edge?" (perpetuos, grid neutral).
Se instrumentó y se midió en testnet:

- **Tooling**: `get_income_history()` en `binance_client.py` (`GET /fapi/v1/income`
  firmado, paginación por `start_time`, limit 1000) + script
  `app/scripts/funding_resumen.py` (corre dentro del contenedor).
- **Medición real** (2026-07-31 → 2026-09-06, 1.090 registros de income):
  FUNDING_FEE neto = **+0,235 USDT** (recibió más de lo que pagó: BTC +0,27 /
  DOGE −0,08 / ETH +0,04 / FIL +0,01 / XRP −0,01 / TRUMP +0,00), = **0,3 % del
  PnL de ciclos** (+75,34 USDT / 416 ciclos). Umbral 5 % → **NO material**.
- **Decisión**: NO contabilizar funding en `pnl_snapshots` ni en el dashboard
  (paso 2 de T22 cancelado). La instrumentación queda para re-medir si cambia
  el régimen (p. ej. posición neta más grande o mainnet).
- **Hallazgo de paso (vale para T9)**: `pnl_snapshots.account_balance` es el
  **availableBalance**, no equity — el inventario abierto migra USDT del margen
  disponible al margen de posición, así que la billetera puede caer con el grid
  en verde (en el período: −178 USDT). No usar `account_balance` como proxy de
  rendimiento mientras haya inventario; la diferencia con `strategy_pnl` se
  explica por eso (+ funding + commissions), no por recargas del faucet
  (en el período no hubo `TRANSFER`). Ver `04-estrategia-y-portafolio.md` §6.

## T20: filtro de régimen continuo — paso 1 OBSERVE (2026-09-06, rama `feat/t20-regime-continuo-20260906`)

D11 o la causa de que un grid deje de cosechar sin que el OUT_OF_RANGE lo
detecte: el mercado pasa a tendencia **dentro** del rango. El ER solo se
evaluaba al lanzar (`derive_interval`, umbral `ER_MAX_TRADEABLE=0.35`). Cambio:

- **`/refresh` reevalúa el ER de cada grid RUNNING en cada ciclo de WF2**
  (mismo plazo `klines_interval` del grid, lookback `ER_LOOKBACK`).
- Helper puro `calculate_efficiency_ratio()` en `indicators.py` (espejo de la
  fórmula inline de `auto_params.py`): `|close[-1]-close[0]| / Σ|Δclose|`.
- Columnas auto-migradas en SQLite: `er_last` y `er_trend_strikes` (conteo de
  ciclos consecutivos en tendencia, se reinicia al volver a plano).
- **`REGIME_FILTER_MODE = "OBSERVE"`** (config): al cruzar 2 ciclos
  (`REGIME_FILTER_STRIKES_TO_ALERT`) sobre el umbral, loguea el evento
  `TREND_REGIME` en `bot_health_events` y devuelve `grid["regime"]` en la
  respuesta de `/refresh`. **No toca el grid.**
- El aviso es por transición (solo el ciclo exacto que cruza el umbral) para
  no spamear mientras la tendencia continúa.
- **Estado:** T20 paso 1 → 🟡. Tablero en **19/22** (T20 cuenta como ✅ paso 1
  por patrón T13).

**🔴 Decisión de producto abierta (quedó pendiente de análisis, no resuelta):**
*si nadie responde al aviso TREND_REGIME, ¿qué es lo mejor para el sistema?*
Opción A: escalar automático a RECENTER/CLOSE (reusar `OUT_OF_RANGE_POLICY`)
tras `REGIME_FILTER_MODE` = "RECENTER"/"CLOSE"; Opción B: solo notificar y
dejar que el grid siga (el OUT_OF_RANGE y MAX_POSITION ya son backstops);
Opción C: dejar de avisar y volver a OBSERVE silente. Hay que decidirlo tras
observar episodios reales (falsos positivos vs. tendencias reales) — anotado
para revisar y analizar en una sesión posterior. Ver `03-plan` T20 paso 2.
**Actualización 2026-11-12:** el backtester (doc 06 §8) probó actuar ante la tendencia
y no mejora; se mantiene `OBSERVE` (ver «Búsqueda de una estrategia mejor» más abajo).

## Búsqueda de una estrategia mejor: nada con ventaja demostrada (2026-11-11 → 2026-11-17)

Contexto: el perfil A2 (100 USD en demo) daba ≈ 0 y se quiso saber si el problema era
de calibración o de estrategia. Se construyó un backtester offline (N6/A7, PR #29) y con
él se probaron varias hipótesis. Detalle y números en `docs/analisis-bot/06` a `09` (no
se repiten aquí).

| Hipótesis | Doc | Resultado |
|---|---|---|
| Grid actual: 180 días de mainnet y 13 variantes de parámetros (SL, TP, ER, política de re-centrado, capital) | 06 §6 | ≈ −3,6 USD (−0,6 %/mes): cosecha +160, arrastre de cierres −164. Ninguna variante crea ventaja |
| A6: actuar ante tendencia con el grid abierto (pausar, cancelar el lado, reducir, cerrar) | 06 §8 | 15 variantes × 6 escenarios, ninguna mejora más allá del ruido: la señal de ER llega tarde |
| Seguimiento de tendencia (canal de Donchian, 4 años) | 07 | +61 % con 100 USD, pero depende de 3 operaciones de 531, ≈ 0 con 1.000 USD y drawdown de 45 % |
| Funding cubierto (spot largo + perpetuo corto) | 08 | Ingreso real y estable pero pequeño y en descenso: ETH siempre dentro +4,6 %/año (drawdown 0,6 %), último año +1,2 % |
| Funding extremo como señal de dirección | 09 | No pasa (5 de 7 criterios fijados antes de correr): una sola operación explica el 84 % de la ganancia |

**Decisiones:**

- No se cambia la estrategia del bot por ninguna de las hipótesis y **no se pasa a dinero
  real**. El grid sigue en demo.
- **A6 no se despliega y `REGIME_FILTER_MODE` sigue en `OBSERVE`.** Esto responde la
  decisión abierta de T20 paso 2 (sección anterior): queda vigente la opción B (solo
  observar y avisar); actuar automáticamente no mostró ventaja en simulación.
- Los simuladores (`app/backtest/trend.py`, `carry.py`, `fundsig.py`) son herramientas
  aparte: no comparten lógica con el bot ni cambian su comportamiento. `fundsig` reusa el
  motor de `trend` mediante el gancho `_decide`; `entry_funding_share` (1.0 por defecto)
  conserva los números del doc 07.
- **Regla de método acordada:** todo experimento de estrategia lleva criterios de
  aprobación por escrito antes de correr, tramo reservado (último año), vecinos de
  parámetros, resultado sin las mejores operaciones, capital de 1.000 USD y controles
  (placebo o señal invertida). Si falla, se cierra la línea sin afinar parámetros para
  rescatarla.
- Para retomar: vigilar el funding medio de 30 días de BTC y ETH; si se sostiene sobre
  10 %/año, la versión simple del funding cubierto (un activo grande, siempre dentro)
  vuelve a tener sentido. Sin probar: reversión tras cascadas de liquidación (exige datos
  intradía de varios años).
- Sesgos a recordar al leer los backtests: universo con supervivencia (solo símbolos hoy
  listados), filtros del exchange de hoy, un solo ciclo de mercado, y el demo sobrestima la
  cosecha por mechas que mainnet no tuvo (doc 06 §5).
- Pendientes de código que salieron del backtester: `MAX_RECENTERS_PER_GRID` se importa
  pero no se aplica, y un re-centrado fallido deja el padre CANCELED con el inventario sin
  dueño (doc 06 §4).

## Incidente: cierre fallido (`-2022`) deja el grid RUNNING y alerta cada 5 min (2026-11-23 → resuelto 2026-11-27)

**Qué pasó.** El grid HYPEUSDT `1c8f951d-761b-45f0-918f-aa1f255e2c88` (NEUTRAL, 7 niveles,
0,11 por orden, creado el 2026-11-14) llegó a +3,02 USD a las 22:46 UTC del 23-nov y
`check-close` disparó TAKE_PROFIT (+3). `cancel_grid` hizo `DELETE /fapi/v1/allOpenOrders`
(200) y la orden de cierre (MARKET + `reduceOnly`, compra de 0,11) fue rechazada por Binance:

`400 {"code":-2022,"msg":"ReduceOnly Order is rejected."}`

`cancel_grid` lanza `ValueError("Orders canceled but position -0.11 HYPEUSDT could NOT be
closed — manual intervention required")` **antes** de pasar el grid a CANCELED. Resultado:
el grid quedó `RUNNING` en SQLite, sin órdenes y sin snapshots (el último es de las 22:51
UTC), y cada ciclo de WF2 repitió cancelar-todo + cierre → mismo error → Telegram
"CHECK-CLOSE FALLIDO". Fueron ≈ 890 alertas en ≈ 74 h. Las ejecuciones de WF2 salían en
`success` porque el aviso es una rama del flujo.

**Qué se verificó.**

- El backend veía la posición real: `replenish_position_amt = -0.11` en `/refresh`, y
  cuadraba con los fills del propio grid (9 compras y 10 ventas = −1 unidad).
- Cuenta en modo de una sola dirección, sin multi-activos, sin órdenes condicionales
  (`openAlgoOrders` vacío), margen aislado, apalancamiento 2. Filtros de HYPE: paso 0,01,
  mínimo 0,01, nocional mínimo 5 (la posición valía ≈ 7 USD) y libro sano.
- La orden de prueba (`/fapi/v1/order/test`) salió aceptada, pero ese endpoint solo valida
  formato y filtros: no sirve para este diagnóstico.
- **Hipótesis descartada:** había 2 órdenes abiertas (ver «órdenes fantasma» abajo) y se
  pensó que chocaban con la compra de cierre. Se cancelaron el 2026-11-26 23:38 UTC y el
  ciclo de las 23:41 siguió fallando con el mismo `-2022`.

**Causa (confirmada por prueba, mecanismo sin explicar).** El demo rechaza con `-2022` la
orden MARKET con `reduceOnly` sobre esa posición, incluso con una cantidad un paso mayor
(0,12), sin órdenes abiertas ni condicionales. Una orden MARKET **sin** `reduceOnly` por la
cantidad exacta de la posición (0,11) se ejecutó y la dejó en cero. No se sabe por qué el
demo rechaza solo la variante reduce-only.

**Resolución.** El 2026-11-27 hacia las 01:03 UTC el dueño ejecutó el guion de cierre de
dos pasos (receta en [[diagnostico-binance]]): el intento reduce-only dio `-2022`, el
intento sin `reduceOnly` cerró la posición. A las 01:06:41 UTC WF2 cerró el grid como
TAKE_PROFIT con **+3,059 USD** y las alertas pararon.

**Hallazgos laterales.**

1. **Órdenes fantasma.** Dos compras límite del grid `afe4a317` (creado el 2026-10-13, uno de
   los 4 heredados), ids `882442412` (0,08 @ 78,904) y `882490369` (0,08 @ 79,482), seguían
   `NEW` en Binance desde octubre mientras la base las daba por `CANCELED`. Cada
   `DELETE allOpenOrders` respondía 200 sin cancelarlas; se cancelaron por ID. El refresh no
   las detectó (`extra_order_ids` salía vacío; no se revisó qué compara ese campo).
2. **Residual de ETH sigue abierto:** corto de 0,020 ETH desde el 2026-11-04 (entrada
   2.325,34, margen aislado, no realizado +12,77 USD el 26-nov), sin ningún grid dueño ni stop.
   Es casi todo el no realizado de la cuenta (+13,35).
3. **El aviso "GRID CERRADO" falla** y bloquea el relanzamiento de T10 (sección siguiente;
   arreglado el mismo día, por verificar).

**Pendiente de código (no iniciado).**

1. Cierre: si Binance rechaza el MARKET `reduceOnly` con `-2022`, reintentar sin `reduceOnly`
   por la cantidad exacta releída de la posición (en modo una dirección no puede invertirla).
   Subir un paso la cantidad **no** sirvió.
2. Tras `cancel_all_open_orders`, listar las órdenes abiertas del símbolo y cancelar por ID
   las que sobrevivan; no fiarse del 200. Registrar las huérfanas.
3. Guardar el código y el texto del error de Binance en `bot_health_events` (hoy solo
   `print`, y no se puede consultar desde Postgres).
4. Estado explícito para cierres fallidos (p. ej. `CLOSE_FAILED`) y alerta deduplicada (una
   vez y luego cada N ciclos) en vez de `RUNNING` + una alerta por ciclo.
5. Misma familia: el re-centrado fallido (doc 06 §4) y el residual de ETH dejan inventario
   sin dueño.

## Bug del aviso "GRID CERRADO": falla y bloquea el relanzamiento de T10 (arreglado el 2026-11-27; verificado el 2026-12-23)

**Síntoma.** Cada ciclo de WF2 que cierra un grid por `check-close` termina en `error` en el
nodo `Notify: Grid Closed` (Telegram) con `ExpressionError: invalid syntax`. Visto el
2026-11-23 14:01 UTC (ZEC, stop-loss) y el 2026-11-27 01:06 UTC (HYPE, take-profit), los dos
cierres cuyas ejecuciones conserva n8n.

**Causa (verificada).** El texto del nodo (`n8n-workflows/workflow2-monitor.json`) guardaba
`\n` como escape JSON, que n8n recibe como un salto de línea **real** dentro de cadenas
JavaScript con comillas simples (`'\n\n📌 Motivo: '`): error de sintaxis. Comprobado con Node:
la expresión original da `SyntaxError: Invalid or unexpected token` en tres casos de prueba y
la corregida se evalúa bien. De los tres workflows del repositorio es el único nodo con ese
defecto; el otro aviso ("CHECK-CLOSE FALLIDO") ya escapaba la barra (`\\n` en el JSON) y
funciona. El texto no cambia desde el commit `db853e1` (2026-09-03) y WF2 se desplegó por
última vez el 2026-10-03. Las dos ejecuciones con error tienen rastros con números de línea
distintos dentro de n8n (versiones distintas), así que no es efecto de una actualización. No se
pudo verificar desde cuándo falla: n8n conserva pocas ejecuciones.

**Consecuencias.**

- `Execute WF1: Relanzar grid` (T10) cuelga de ese aviso, así que no se ejecuta cuando falla.
  Verificado en el cierre de HYPE (27-nov 01:06 UTC): no hubo ninguna ejecución de WF1
  posterior (la siguiente fue la programada de las 05:00). En cierres anteriores no se puede
  comprobar si WF1 se lanzó y decidió no abrir grid (esas ejecuciones ya no existen); lo que sí
  consta es que los grids siguientes a HUMA, ICNT y ZEC aparecieron en marcas de 4 h (21:01,
  09:01 y 17:01), no a los minutos del cierre.
- El ciclo se aborta en ese punto: los grids que quedaban en el lote no hacen refresh ni
  check-close hasta el ciclo siguiente.
- El aviso de cierre por Telegram no se envía (el nodo falla antes).
- Contexto: el doc 05 §11 contó 10 errores de WF2 en ≈ 3.400 ejecuciones hasta el 8-nov,
  compatibles con un error por cierre.

**Arreglo (PR 33, mergeado el 2026-11-27, commit `20f8d16`).**

1. Escapar los saltos de línea del aviso (`\\n` en el JSON).
2. `onError: continueRegularOutput` en los 6 nodos de Telegram de WF2 (Grid Closed, Check-close
   Error, Refresh Error, No Running Grids, Order Canceled Externally y Bot sin grids 15 min),
   para que un fallo de aviso no aborte el ciclo ni impida el relanzamiento o el watchdog.
   Contrapartida: un aviso que falle ya no marca la ejecución como `error`; hay que mirar el
   nodo.

Verificación hecha: el archivo conserva sus saltos de línea (CRLF) y las conexiones; solo
cambian el texto del aviso y `onError` en esos 6 nodos (7 líneas). Al mergear, el push a `main`
sincronizó solo WF2 con producción (`n8n-sync.yml`, éxito) y no desplegó el backend.
Comprobado en n8n: `updatedAt` 2026-11-27 01:29 UTC, el aviso con `\\n` y `onError` en los
6 nodos de Telegram. **Verificado en un cierre real** (SKYAI,
2026-12-23 07:56 UTC): el mensaje "GRID CERRADO" salió y lanzó WF1. Queda un defecto menor: muestra
"PnL Total: N/A". Al volver a funcionar el relanzamiento, WF1 usará su chat de respaldo
porque WF2 no le pasa `chatId`. **2026-12-24:** por decisión de Daniel ese chat pasa de
`1060878323` (otra persona) a `1561962049` (el suyo), solo a él.

## Estado al 2026-12-23: historial sin ventaja, kill-switch y grid de ENA sin dueño

Sesión «PC1 - Bot monetización y efectividad» (`local_d3476b6c-8edd-4cc7-96cf-96328790582b`).
Números y método en `docs/analisis-bot/10-historial-apis-seguimiento.md`.

- 33 operaciones en vivo desde el 2026-10-27: +4,68 USD, t = 0,41; sin la mejor, −0,58. Repetidas
  con velas de mainnet: ≈ −5,5. **No se pasa a dinero real.**
- **El kill-switch no se rearma solo.** Si salta por pérdida diaria, `/reanudar` antes de las
  00:00 UTC lo vuelve a disparar en el primer ciclo, porque suma los cierres del día UTC.
- Un grid `CANCELED` sin fila en `historical_grid_logs` indica inventario posiblemente huérfano
  (ENA `982a386d`, 2026-12-05). Compatible con el re-centrado fallido del doc 06 §4; sin arreglar.
- `GET /api/v1/account/exposure` (v1.19.0) cruza posiciones y órdenes de Binance con los grids
  RUNNING y marca huérfanas. Si Binance falla responde 502, nunca "limpio".
- `scripts/seguimiento_diario.py` resume el día (solo GET) y lo corre la tarea programada
  `seguimiento-diario-trading` de PC1. nginx rechaza (403) el User-Agent por defecto de Python.

## Cierres que no abandonan posiciones (2026-12-23, v1.20.0)

(sesión «PC1 - Bot monetización y efectividad», local_d3476b6c-8edd-4cc7-96cf-96328790582b)

- **Re-centrado fallido:** si `create_grid` rechaza al hijo, el padre vuelve a RUNNING y se
  cierra a mercado con motivo `RECENTER_FAILED`. Antes quedaba CANCELED con la posición abierta.
- **`_close_position`:** primero `reduceOnly`. Solo ante el rechazo `-2022` relee la posición y
  repite sin `reduceOnly` por la cantidad exacta. Con un timeout u otro error NO se usa ese
  respaldo: la primera orden pudo ejecutarse y la segunda abriría una posición contraria.
- **Posición ilegible ≠ posición cero:** si Binance no responde, el grid sigue RUNNING y se
  reintenta; ya no se da por cerrado.
- **Eventos nuevos en `bot_health_events`:** `CLOSE_FAILED` (con código y texto de Binance),
  `RECENTER_FAILED` y `ZOMBIE_ORDERS`. `RESIDUAL_POSITION` relee hasta 4 veces antes de avisar.
- **WF2:** con el kill-switch activo no avisa ni relanza WF1 cada 15 min. Queda el aviso de la
  corrida de WF1 de cada 4 h. Si no se puede consultar el estado, actúa como antes.
- **WF1 (en `main` desde el 2026-12-23):** el rechazo "Kill-switch ENGAGED" ya no se
  trata como error: avisa "BOT EN PAUSA" con la instrucción de `/reanudar` y no llama al LLM de
  diagnóstico. Depende de ese texto del backend: si cambia en `create_grid`, ajustar
  `Interpret Grid Result`.
- **Hipótesis descartadas ese día:** pausa por par tras pérdida (doc 11) y rebote tras caídas
  (doc 12). Van cinco ideas de estrategia sin ventaja demostrada, además de los ajustes del grid.
