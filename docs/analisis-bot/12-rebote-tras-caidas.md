---
title: "Rebote tras caídas bruscas (cascadas de liquidación): criterios y resultado"
type: analisis
status: criterios escritos antes de correr
started: 2026-12-23
updated: 2026-12-23
related: ["07-seguimiento-tendencia.md", "08-funding-cubierto.md", "09-funding-senal.md"]
---

# Rebote tras caídas bruscas

**Idea económica:** cuando el precio cae muy rápido, las liquidaciones obligan a
vender a cualquier precio. Quien compra ahí presta liquidez y podría cobrar por
ello. Es la quinta hipótesis de estrategia que se prueba.

## 1. Criterios (escritos ANTES de correr)

Código: `backend-python/app/backtest/crash.py` (`python -m app.backtest.crash`).

- **Datos:** velas de 1 h de mainnet, 2022-11-11 → 2026-11-11. Universo: cada día,
  los 40 perpetuos USDT con más volumen de los 30 días previos (ranking a esa
  fecha, con ≥ 90 días de historia).
- **Señal base:** al cerrar una hora, el precio cayó ≥ 10 % en 4 horas y el volumen
  de esas 4 horas es ≥ 2 veces el normal de las 24 previas.
- **Operación:** compra a la apertura de la hora siguiente y vende 24 h después.
  Sin stop. Una operación por par a la vez.
- **Costos:** 0,05 % de comisión + 10 bps de slippage por lado. Sin funding.
- **Estadística:** las caídas llegan en grupo, así que cada DÍA de entrada cuenta
  como una sola observación (promedio de sus operaciones).
- **Cartera:** 1.000 USD, 10 % del capital por operación, máximo 10 a la vez.
- **Tramo reservado:** 2025-11-11 → 2026-11-11.
- **Vecinos (8):** caída 7 % y 15 %; ventana 2 h y 8 h; salida 12 h y 48 h;
  volumen sin filtro y 3 veces.
- **Controles:** el mismo par 7 días después (placebo) y el espejo (vender tras
  una subida de 10 %).

Se aprueba solo si se cumple TODO:

1. Desarrollo: rendimiento neto medio por día > 0 con t ≥ 2,5 (más exigente que 2
   porque ya se probaron cuatro ideas).
2. Tramo reservado: media neta > 0.
3. Al menos 7 de los 8 vecinos con media > 0 en desarrollo.
4. Sin los 5 mejores días, el desarrollo sigue > 0.
5. Supera al placebo en desarrollo y en el tramo reservado.
6. La cartera rinde ≥ 10 % anual con drawdown ≤ 25 % en los 4 años.

Si falla, se cierra la línea sin ajustar parámetros.
