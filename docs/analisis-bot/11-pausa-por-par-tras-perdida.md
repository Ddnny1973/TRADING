---
title: "Pausa por par después de una pérdida: criterios y resultado"
type: analisis
status: criterios escritos antes de correr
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
