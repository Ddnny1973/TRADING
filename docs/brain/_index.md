---
title: "Hub — Cerebro digital de TRADING"
type: hub
app: trading-grid-bot
repo: TRADING
tags: [hub, grid-trading, n8n, binance]
related:
  - "[[infra-multi-servidor]]"
  - "[[n8n-sync-y-gotchas]]"
  - "[[decisiones-tecnicas]]"
updated: 2026-12-23
owner: dueño del repo
---

# TRADING — Cerebro digital

## Qué es este repo

Sistema de **grid trading autónomo para Binance Futures**, compuesto por:

- **Backend FastAPI** ([backend-python/](../../backend-python/)) — único componente de
  código de aplicación en este repo. Expone la API de grids (crear, refrescar,
  cerrar por SL/TP/expiración, calcular PnL) y calcula parámetros de mercado
  (ATR, tamaño de posición) vía `app/auto_params.py` y `app/services/`.
- **Workflows n8n** ([n8n-workflows/](../../n8n-workflows/)) — orquestación externa:
  Workflow 1 (decisión de mercado con IA, hoy NVIDIA NIM/DeepSeek — ver
  [[decisiones-tecnicas]]), Workflow 2 (monitor cada 15 min), Workflow 3
  (comandos Telegram: `/lanzar`, `/monitorear`, `/estado`). Son la fuente de
  verdad de los `.json`; el backend NO tiene scheduler interno ni envía
  webhooks salientes — todo el polling lo dispara n8n.
- **Dashboard web** (`GET /dashboard` + `/api/v1/dashboard/data`, servido por
  el mismo backend FastAPI) — visualiza performance leyendo `postgres-trading`
  en vivo. Incluye sección **Operaciones Activas** que consulta SQLite en
  tiempo real (grids RUNNING, órdenes abiertas, PnL vivo). Ver
  [[analisis-bot-monitoreo]] y [[decisiones-tecnicas]].
- **Docs de producto/operación** ya extensamente cubiertos en [docs/00-START/](../00-START/)
  hasta [docs/90-APPENDICES/](../90-APPENDICES/) (estructura numerada, ver
  [docs/00-START/02-tabla-contenidos.md](../00-START/02-tabla-contenidos.md)).

Este `docs/brain/` **no duplica** esa documentación de producto. Complementa
con conocimiento tácito de infraestructura/operación que hoy solo vivía en
memoria de sesiones de IA y no estaba escrito en ningún archivo del repo.

## Mapa de contenido

- [[infra-multi-servidor]] — topología real de despliegue (2 servidores físicos
  distintos + bastión nginx), por qué nombres de red iguales en compose NO
  implican red compartida, y el fix de conectividad usado.
- [[n8n-sync-y-gotchas]] — cómo se sincronizan los `.json` de `n8n-workflows/`
  hacia la instancia real de n8n (pipeline automático + método manual), y
  gotchas de la API de n8n (payload aceptado, encoding UTF-8 en PowerShell,
  Community Edition sin `$vars`). Incluye el **acceso por MCP** para que un
  agente diagnostique ejecuciones y compare repo↔desplegado, y la receta
  "el bot no crea grids", la receta "CHECK-CLOSE FALLIDO" repetido y el desfase de +5 h
  de `postgres-trading`.
- [[decisiones-tecnicas]] — decisiones de producto/arquitectura tomadas y su
  razón (proveedor de IA, límites de seguridad, alcance de la fase actual).
  Desde 2026-10-26 (A3) la puerta determinista decide y el LLM de WF1
  (`gpt-4o-mini`) solo registra y avisa si discrepa: un modelo retirado ya no
  deja al bot sin grids. También documenta A2 (perfil microcapital de 100 USD
  en el demo), la deriva repo↔producción de WF1, la convención de merge por
  squash y la higiene de ramas. Desde 2026-11-25 también la búsqueda de estrategia (docs
  06–09, sin ventaja), el incidente del cierre fallido `-2022` (grid HYPE, resuelto el
  2026-11-27) y el bug del aviso "GRID CERRADO", que bloquea el relanzamiento (T10; arreglado el
  2026-11-27, verificado el 2026-12-23) y el estado al 2026-12-23.
- [[analisis-bot-monitoreo]] — línea de trabajo en curso: diseño de tablas
  de monitoreo en Postgres (`grid_cycles`, `pnl_snapshots`) para poder medir
  rentabilidad real del bot antes de decidir el paso a dinero real, más el
  **diagnóstico de rentabilidad del 2026-08-31** (el bot pierde ~8 USD: la
  reposición está bloqueada y los cierres cristalizan la pérdida). Ver
  también `docs/analisis-bot/` (carpeta de análisis evolutivos, distinta de
  `docs/brain/` y de `Analisis Propios/`), en particular
  `03-plan-mejoras-rentabilidad.md` — plan accionable de 22 tareas (tablero
  al día: **19/22 hechas**, ver [[decisiones-tecnicas]]) — y
  `04-estrategia-y-portafolio.md` — por qué el grid es short-vol, qué
  estrategias añadir (y cuáles descartar) y por qué no se pueden correr dos
  estrategias sobre el mismo símbolo.
  `05-arranque-capital-real-100usd.md` (2026-10-25) — plan para pasar a
  dinero real con ~100 USD: viabilidad con capital chico (BTC/ETH quedan
  fuera por nocional mínimo), escenarios de rendimiento, cripto vs bolsa,
  pertinencia de las 22 tareas y tareas nuevas N1–N6 (GTX, stop en exchange,
  switch de entorno, backtester).
  Su §11 (2026-11-08) es el corte de mitad de ventana del perfil A2: operación
  sana, rendimiento ≈ 0 (bot −1,2 / Binance +1,4 USD), muestra insuficiente y
  un residual ETH sin cerrar. Su §12 (2026-11-27) es el corte final: ≈ −1,3 USD según
  el bot (−1,5 neto en Binance), ningún criterio del §9 cumplido, incidente HYPE resuelto y
  residual de ETH todavía abierto.
  `06-backtester.md` (2026-11-11) — backtester offline (N6) en
  `backend-python/app/backtest/` (`python -m app.backtest`): reusa
  `auto_derive_params` con velas de mainnet y replica WF1/WF2. Validado contra
  la ventana A2; hallazgos: el demo tiene mechas que mainnet no tuvo (sobrestima
  la cosecha), 180 días en mainnet dan ≈ 0 (cosecha +160 / arrastre −164 USD) y
  ningún ajuste de SL/TP/ER crea ventaja. Su §8 (2026-11-12) prueba A6
  (actuar ante `TREND_REGIME`: pausar, cancelar el lado, reducir, cerrar):
  tampoco mejora, la señal de ER llega tarde; `REGIME_FILTER_MODE` sigue en
  `OBSERVE`.
  `07-seguimiento-tendencia.md` (2026-11-12) — hipótesis contraria al grid:
  seguimiento de tendencia (canal de Donchian, `python -m app.backtest.trend`)
  sobre 4 años de velas diarias y funding real. +61 % con 100 USD pero no
  robusto (depende de 3 operaciones de 531, ≈ 0 con 1.000 USD y en el año
  reservado, drawdown 45 %): no se implementa. Siguiente hipótesis: cobro de
  funding con posición cubierta.
  `08-funding-cubierto.md` (2026-11-12) — cobro de funding con spot largo +
  perpetuo corto (`python -m app.backtest.carry`), 4 años: ingreso real y
  estable pero pequeño y en descenso (ETH siempre dentro +4,6 %/año, drawdown
  0,6 %; último año +1,2 %). Elegir monedas por funding alto no mejora y añade
  riesgo de inversión del funding. No se implementa; resume las tres hipótesis.
  `10-historial-apis-seguimiento.md` (2026-12-23) — el historial en vivo no demuestra ventaja
  (33 operaciones, t = 0,41), qué APIs faltan, seguimiento diario y orden de trabajo.
  `09-funding-senal.md` (2026-11-17) — funding extremo como señal de dirección
  (`python -m app.backtest.fundsig`), con criterios de aprobación fijados antes
  de correr: no pasa (5 de 7). El +25 % de la base sale casi todo de una sola
  operación (RAVEUSDT, ×3,7 en 5 días); sin ella ≈ 1 %/año. Línea cerrada.

- [[diagnostico-binance]] — receta para cuando el bot y Binance no coinciden: qué ve la API
  del backend, dónde está el error real de Binance, guiones de diagnóstico (solo lectura),
  cancelación de órdenes huérfanas y cierre en dos pasos de una posición atascada; casos
  conocidos (HYPE `-2022`, órdenes fantasma, residual de ETH).
- **Estado al 2026-11-27:** la ventana de medición A2 cerró (≈ −1,3 USD, doc 05 §12) y ninguna
  alternativa de estrategia mostró ventaja (docs 06–09). Abiertos: el residual de ETH (corto
  de 0,020 sin grid dueño), el aviso "GRID CERRADO" que bloquea el relanzamiento tras cada
  cierre (arreglado el 2026-11-27, por verificar, [[decisiones-tecnicas]]), huecos diarios de monitoreo sin explicar
  ([[analisis-bot-monitoreo]]) y el arreglo de código del cierre fallido.

## Puntos de entrada existentes (no duplicar, solo enlazar)

- [README.md](../../README.md) — índice maestro del repo.
- [docs/00-START/01-inicio-rapido.md](../00-START/01-inicio-rapido.md) — setup en 30 min.
- [docs/10-ARQUITECTURA/01-componentes.md](../10-ARQUITECTURA/01-componentes.md) — arquitectura lógica del sistema.
- [docs/70-DEVELOPMENT/01-code-structure.md](../70-DEVELOPMENT/01-code-structure.md) — anatomía del código backend.
- [n8n-workflows/README.md](../../n8n-workflows/README.md) — procedimiento de sync repo→n8n.

## Aplicación de una sola pieza

Este repo es autocontenido (no hay repos hermanos en el workspace). La
infraestructura de n8n corre en servidores separados fuera de este repo — ver
[[infra-multi-servidor]] para los detalles de esa topología.
