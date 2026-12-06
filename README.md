# Gemelo Digital Urbano — MVP Final (Cruce Tobalaba · MUT, Santiago)

**Hack Infra Futuro 2026** — *«¿Cómo reducirías la congestión sin mover el taco a otra calle? Pruébalo con un gemelo digital.»*

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/drescdr/MVP-final)

> **Demo web compartida (para el equipo y jurado):** Haz clic en **Deploy to Render** arriba (usa `render.yaml` + Python stdlib puro, levanta en ~30 s sin instalar PyTorch/YOLO y soporta **sesiones independientes por navegador** vía `X-Session-Id`).

Aplicación web interactiva con **Vista Dual Sincronizada (`A0` Realidad Calibrada vs. Escenario Simulado)**, motor microscópico multi-carril de partículas viales, propagación de ondas HCM (`descarga_fisica` / `hibrido_hcm`) a intersecciones vecinas (con `Encomenderos_out` unidireccional al Norte) y validación empírica contra 30 clips reales de visión computacional (cámara MUT Ledrium).

---

## 1. Ejecución en 1 comando (sin dependencias externas para correr la app)

```powershell
python app.py
```

Abre automáticamente `http://127.0.0.1:8000` (o usa `python app.py --port 8000 --no-browser`).

### Otros scripts útiles
```powershell
# Re-ejecutar calibración oficial A0 + pruebas Ceteris Paribus
python calibracion_a0.py

# Re-ejecutar Monitor Comparable v3 (30 ventanas de 60s contra data_final/)
python monitor_comparable.py --perfil-real --warmup 120
```

---

## 2. Arquitectura Integrada (4 Pilares)

| Pilar | Archivos | Rol |
| :--- | :--- | :--- |
| **1. Motor de Simulación + Ondas** | `simulador_particulas.py`, `ondas.py`, `tiemposem.py` | Partículas multi-carril sin colisiones, rutas curvas `cruce_*`, demora HCM, ondas complejas hacia nodos vecinos y generador CRN (`rng_demanda`) para demanda 100% idéntica entre escenarios. |
| **2. Realidad Calibrada `A0`** | `escenario_a0_realidad.json`, `calibracion_a0.py`, `contrato_comparacion_a0.json` | Escenario base calibrado a **Punta Tarde Diurna (13:00–18:00, N=11 clips con luz plena)**: **`GEH = 0,57`** (100% accesos `< 5`), error relativo de flujo **`2,3%`** (antes: `GEH 13,48` / `49,1%`). |
| **3. Datos Reales CV + Monitor v3** | `data_final/`, `monitor_comparable.py`, `cv_pipeline/` | Mediciones reales de 30 clips de cámara MUT (3 accesos, 5 salidas, matriz O-D y composición `86,0%` auto / `8,5%` bus / `5,2%` camión / `0,3%` moto). Validación 30×60s: **`GEH = 1,60`** (100% `< 5`). |
| **4. App Dual + Panel de Deltas** | `app.py`, `static/index.html`, `static/cruce_tobalaba.png` | Servidor HTTP dual en *lockstep* (`< 2 ms/tick`) + UI que inicia en **A0 Realidad**, se divide en `300 ms` al primer cambio y despliega panel colapsable con deltas coloreados y **Veredicto Anti-Traslado de Taco**. |

---

## 3. Guion de Demo en Vivo (3 minutos)

1. **Problema y Realidad `A0` (30 s):**
   - Muestra la pantalla inicial única corriendo **`A0 · Realidad Calibrada`** (cruce Tobalaba–MUT, 13:00–18:00). Explica que los flujos, pistas y composición vienen de visión computacional real (`data_final`).
2. **Interacción → Vista Dual + Veto de Taco Trasladado (60 s):**
   - Haz clic en **`A3 · Desbalance 66s / 10s`** y pulsa **`⚡ +120 s`**.
   - La pantalla se divide en dos: izquierda `A0`, derecha `Simulado` con los **mismos vehículos (CRN)**.
   - Muestra la vista **`Ondas Vecinas`** y el badge rojo **`🚨 Taco Trasladado`**: aunque baja la demora en Apoquindo, la congestión sube `+12 a +18 pp` en los nodos vecinos de Tobalaba.
3. **Solución sin mover el taco + Panel de Indicadores (60 s):**
   - Haz clic en **`A1 · Ciclo Ágil UOCT (62s)`** y pulsa **`⚡ +120 s`**.
   - Despliega el **Panel Inferior**: lee los 3 indicadores clave (Flujo descargado, Demora vehicular/persona y Ocupación de cola) mostrando mejora sin saturar nodos adyacentes.
4. **Evidencia de Calibración (30 s):**
   - Cambia a la pestaña **`Calibración Real CV vs. A0`** en el panel inferior: muestra la tabla transparente **Antes (`GEH 13,48`) → Después (`GEH 0,57`, error `2,3%`)** junto a la captura real de calibración de la cámara MUT.
