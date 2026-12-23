---
title: "Rebote tras caídas bruscas (cascadas de liquidación): criterios y resultado"
type: analisis
status: probada — no pasa, línea cerrada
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

## 2. Resultado (2026-12-23): NO pasa

304 pares. Rendimiento neto por operación, promediado por día de entrada.

| Variante | Desarrollo (3 años) | t | Reservado (último año) | t |
|---|---|---|---|---|
| **Base** | **−0,42 %** | −0,43 | **+4,23 %** | 2,41 |
| Caída 7 % | +0,07 % | 0,14 | +2,25 % | 1,78 |
| Caída 15 % | −1,01 % | −0,41 | +4,52 % | 1,75 |
| Ventana 2 h | −0,99 % | −0,73 | +1,52 % | 0,93 |
| Ventana 8 h | −0,31 % | −0,36 | +0,08 % | 0,05 |
| Salida 12 h | +0,13 % | 0,15 | +2,04 % | 1,41 |
| Salida 48 h | +0,77 % | 0,56 | +4,46 % | 1,78 |
| Sin filtro de volumen | −0,46 % | −0,64 | +0,64 % | 0,66 |
| Volumen x3 | −1,75 % | −1,30 | +2,33 % | 1,21 |
| Placebo (+7 días) | −0,09 % | −0,14 | +0,51 % | 0,43 |
| Espejo (vender subidas) | +0,10 % | 0,21 | +1,24 % | 1,17 |

| Cartera de 1.000 USD | Final | Anual | Drawdown |
|---|---|---|---|
| 4 años | 2.417 | +24,7 % | 49,2 % |
| Desarrollo | 1.024 | +0,8 % | 35,7 % |
| Reservado | 2.360 | +136 % | 32,1 % |

| Criterio | Resultado |
|---|---|
| 1. Desarrollo > 0 con t ≥ 2,5 | ❌ −0,42 %, t −0,43 |
| 2. Reservado > 0 | ✅ +4,23 % |
| 3. 7 de 8 vecinos > 0 | ❌ 3 de 8 |
| 4. Sin los 5 mejores días > 0 | ❌ −1,41 % |
| 5. Supera al placebo en ambos tramos | ❌ en desarrollo no |
| 6. ≥ 10 % anual con drawdown ≤ 25 % | ❌ drawdown 49 % |

**La trampa:** quien mire solo el último año ve +136 %. Los tres años anteriores dan
≈ 0. Además, SIREN y LAB suman ≈ 78 % de la suma neta de retornos de ese año: son monedas
pequeñas y muy manipulables, donde 10 bps de slippage es optimista.

**Límites:** no están los pares retirados antes de armar la caché, que tienden a
caer sin rebotar (el sesgo favorece a la estrategia, y aun así falla); sin funding;
el 11-nov-2026 cierra los datos.

## 3. Observación posterior (no es evidencia)

En desarrollo la media por operación es +2,9 % y por día −0,4 %, porque unos pocos
días de caída general traen muchas operaciones buenas (el 2025-02-03, 22 pares con
+25 % de media). Puede que solo reboten las caídas de TODO el mercado. Se vio
después de mirar los datos y son muy pocos días: probarlo exigiría criterios nuevos
y datos que aún no existen (desde el 2026-11-11). No se usa para decidir.
