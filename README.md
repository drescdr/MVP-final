# Gemelo Digital Urbano — MVP Final (Cruce Tobalaba · MUT, Santiago)

**Hack Infra Futuro 2026** — *«¿Cómo reducirías la congestión sin mover el taco a otra calle? Pruébalo con un gemelo digital.»*

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/drescdr/MVP-final)

> **Demo web compartida (para el equipo y jurado):** Haz clic en **Deploy to Render** arriba (usa `render.yaml` + Python stdlib puro, levanta en ~30 s sin instalar PyTorch/YOLO y soporta **sesiones independientes por navegador** vía `X-Session-Id`).

Aplicación web interactiva con **Vista Dual Sincronizada (`A0` Realidad Calibrada vs. Escenario Simulado)**, motor microscópico multi-carril de partículas viales, propagación de ondas HCM (`descarga_fisica` / `hibrido_hcm`) a intersecciones vecinas (con `Encomenderos_out` unidireccional al Norte) y validación empírica contra 30 clips reales de visión computacional (cámara MUT Ledrium).

---

## 1. Instalación

### 1.1 Requisitos

| Requisito | Detalle |
| :--- | :--- |
| Python | **3.11 o superior** (recomendado 3.12). Verificar con `python --version`. |
| Sistema operativo | Linux / macOS / Windows 10+ (la app es multiplataforma; usa `python` como comando de Python). |
| Dependencias web | **Ninguna** — la app web (`app.py` + `visualizador.py` + `simulador_particulas.py` + `ondas.py` + `tiemposem.py`) usa solo la biblioteca estándar de Python. |
| Dependencias CV (opcional) | `requirements.txt`: PyTorch (CUDA o CPU), Ultralytics/YOLO, supervision, OpenCV, numpy, scipy, openpyxl, yt-dlp. **Solo para el pipeline offline** `cv_pipeline/` y `monitor_comparable.py`. |

### 1.2 Instalación rápida (recomendada)

Desde la raíz del proyecto:

```bash
python install.py
```

El script hace automáticamente:

1. Comprueba que la versión de Python es ≥ 3.11.
2. Crea un entorno virtual `.venv/` (ignorado por git).
3. Actualiza `pip` dentro del venv.
4. Instala `requirements-web.txt` (stdlib puro; no descarga nada pesado).
5. Ofrece arrancar la app (o usa `--run` para arrancarla directamente).

Opciones de `install.py`:

| Opción | Efecto |
| :--- | :--- |
| `python install.py` | Instala el entorno web y pregunta si arrancar la app. |
| `python install.py --run` | Instala y arranca la app inmediatamente. |
| `python install.py --no-run` | Instala sin arrancar la app. |
| `python install.py --no-venv` | No crea venv; usa el Python actual. |
| `python install.py --cv` | Además instala el pipeline CV offline con PyTorch CUDA (cu124) — **pesado** (~2–6 GB). |
| `python install.py --cv-cpu` | Además instala el pipeline CV offline con PyTorch CPU (~200 MB). |

> Si no tienes GPU NVIDIA, usa siempre `--cv-cpu` (o nada, si solo quieres la app web).

### 1.3 Instalación manual (sin `install.py`)

```bash
# 1. Crear entorno virtual
python -m venv .venv

# 2. Activarlo
#    Linux/macOS:
source .venv/bin/activate
#    Windows (PowerShell):
#    .venv\Scripts\Activate.ps1
#    Windows (cmd):
#    .venv\Scripts\activate.bat

# 3. Actualizar pip e instalar dependencias web (stdlib — no descarga paquetes)
python -m pip install --upgrade pip
python -m pip install -r requirements-web.txt
```

### 1.4 Pipeline de visión computacional offline (opcional)

Solo si necesitas re-procesar los 30 clips reales (`cv_pipeline/`) o re-ejecutar el monitor comparable (`monitor_comparable.py`). **No es necesario para la app web.**

```bash
# Opción A — con GPU NVIDIA (CUDA cu124):
python -m pip install torch torchvision --index-url https://download.pytorch.org/whl/cu124
python -m pip install -r requirements.txt

# Opción B — solo CPU:
python -m pip install torch torchvision
python -m pip install -r requirements.txt
```

O directamente con el instalador:

```bash
python install.py --cv      # GPU NVIDIA (CUDA cu124)
python install.py --cv-cpu  # CPU
```

> `torch` y `torchvision` están separados deliberadamente: instalar primero con el índice CUDA oficial evita que pip instale por error la compilación solo-CPU en Windows.

---

## 2. Ejecución

### 2.1 App web (principal)

```bash
python app.py
```

O con el venv creado por `install.py`:

```bash
.venv/bin/python app.py          # Linux/macOS
.venv\Scripts\python.exe app.py  # Windows
```

La app:

- Levanta el servidor HTTP en `http://127.0.0.1:8000` (o `$PORT` si está definido).
- Abre automáticamente el navegador (se omite si `--no-browser` o si `$PORT` está definido).
- Sirve `static/index.html` + API JSON; sesiones independientes por navegador (`X-Session-Id`).

Opciones:

```bash
python app.py --host 127.0.0.1 --port 8000 --escenario escenario_tobalaba.json --seed 42
python app.py --no-browser          # no abrir navegador automáticamente
python app.py --help                # ayuda completa
```

Variables de entorno:

| Variable | Efecto |
| :--- | :--- |
| `PORT` | Puerto de escucha (default `8000`). |
| `HOST` | Host de escucha (default `127.0.0.1`; `0.0.0.0` si `PORT` está definido). |

### 2.2 Otros scripts útiles

```bash
# Re-ejecutar calibración oficial A0 + pruebas Ceteris Paribus
python calibracion_a0.py

# Re-ejecutar Monitor Comparable v3 (30 ventanas de 60s contra data_final/)
# Requiere dependencias CV (ver 1.4): numpy, openpyxl, cv2, etc.
python monitor_comparable.py --perfil-real --warmup 120
```

---

## 3. Arquitectura Integrada (4 Pilares)

| Pilar | Archivos | Rol |
| :--- | :--- | :--- |
| **1. Motor de Simulación + Ondas** | `simulador_particulas.py`, `ondas.py`, `tiemposem.py` | Partículas multi-carril sin colisiones, rutas curvas `cruce_*`, demora HCM, ondas complejas hacia nodos vecinos y generador CRN (`rng_demanda`) para demanda 100% idéntica entre escenarios. |
| **2. Realidad Calibrada `A0`** | `escenario_a0_realidad.json`, `calibracion_a0.py`, `contrato_comparacion_a0.json` | Escenario base calibrado a **Punta Tarde Diurna (13:00–18:00, N=11 clips con luz plena)**: **`GEH = 0,57`** (100% accesos `< 5`), error relativo de flujo **`2,3%`** (antes: `GEH 13,48` / `49,1%`). |
| **3. Datos Reales CV + Monitor v3** | `data_final/`, `monitor_comparable.py`, `cv_pipeline/` | Mediciones reales de 30 clips de cámara MUT (3 accesos, 5 salidas, matriz O-D y composición `86,0%` auto / `8,5%` bus / `5,2%` camión / `0,3%` moto). Validación 30×60s: **`GEH = 1,60`** (100% `< 5`). |
| **4. App Dual + Panel de Deltas** | `app.py`, `static/index.html`, `static/cruce_tobalaba.png` | Servidor HTTP dual en *lockstep* (`< 2 ms/tick`) + UI que inicia en **A0 Realidad**, se divide en `300 ms` al primer cambio y despliega panel colapsable con deltas coloreados y **Veredicto Anti-Traslado de Taco**. |

---

## 4. Guion de Demo en Vivo (3 minutos)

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
