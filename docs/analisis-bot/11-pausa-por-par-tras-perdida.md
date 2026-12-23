---
title: "Pausa por par después de una pérdida: criterios y resultado"
type: analisis
status: probada — no pasa, no se implementa
started: 2026-12-23
updated: 2026-12-23
related: ["06-backtester.md", "10-historial-apis-seguimiento.md"]
---

# Pausa por par después de una pérdida

**Origen:** el 2026-12-22/23 el bot relanzó SKYAIUSDT cuatro veces seguidas en
~13 h y perdió ≈ 4,1 USD. No hay nada que impida volver enseguida al par que
acaba de perder. Hipótesis: esperar unas horas evita pérdidas en cadena.

## 1. Criterios (escritos ANTES de correr)

Regla: si un grid cierra con PnL < 0, su par no se relanza durante H horas. Los
demás pares siguen disponibles.

- **Base:** H = 24. Vecinos: 6, 12, 48 y 72. Referencia: H = 0 (hoy).
- **Datos:** velas de mainnet, 60 pares, 2026-05-15 → 2026-11-11 (180 días),
  perfil A2 de 100 USD, llenados `through` y `touch`.
- **Ruido:** cada configuración se corre con 4 inicios (0, 1, 2 y 3 días después);
  se compara el promedio.
- **Tramo aparte:** 2026-11-11 → 2026-12-23.

Se aprueba solo si se cumple TODO:

1. Con H = 24 la mejora media es ≥ 10 USD, en `through` y en `touch`.
2. H = 12 y H = 48 también mejoran, en ambos modos.
3. La mejora es positiva en las dos mitades del periodo.
4. El drawdown máximo medio no aumenta.
5. En el tramo aparte no empeora más de 3 USD.

Si falla, no se implementa y no se buscan otras duraciones.

## 2. Resultado (2026-12-23): NO pasa

PnL y mejora frente a hoy, en USD, promedio de 4 inicios. Se usaron 57 pares: los
demás no tenían velas de todo el periodo.

| Pausa | `through` | Mejora | `touch` | Mejora |
|---|---|---|---|---|
| 0 h (hoy) | −10,2 | — | −2,4 | — |
| 6 h | −0,3 | +10,0 | +1,0 | +3,4 |
| 12 h | −9,1 | +1,1 | +6,6 | +9,0 |
| **24 h** | **−12,6** | **−2,3** | **−5,5** | **−3,1** |
| 48 h | −9,5 | +0,7 | −10,6 | −8,1 |
| 72 h | −9,2 | +1,0 | −10,6 | −8,1 |

- Falla el criterio 1 (24 h empeora en ambos modos), el 2 (48 h empeora en `touch`),
  el 3 (segunda mitad negativa) y el 5 (tramo aparte: +1,2 → −6,3, es decir −7,5).
- 6 h sale mejor, pero elegirla ahora sería escoger el número ganador después de
  verlo: sus vecinos no la acompañan de forma consistente.
- La serie de SKYAI fue una anécdota. **No se implementa.** La opción queda en el
  simulador (`--loss-cooldown`), apagada.
- El grid sin cambios vuelve a dar negativo en estos 180 días.
