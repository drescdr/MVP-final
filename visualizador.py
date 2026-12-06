"""
VISUALIZADOR WEB EN TIEMPO REAL — Gemelo Digital Cruce Tobalaba
Conecta directamente el motor `Simulador` de `simulador_particulas.py` con
un servidor HTTP local (solo biblioteca estándar) y una interfaz HTML5 Canvas.

Ejecución:
    python visualizador.py
Opciones:
    python visualizador.py --port 8000 --escenario escenario_tobalaba.json --seed 42
    python visualizador.py --no-browser
"""

import argparse
import copy
import csv
import io
import json
import math
import mimetypes
import os
import sys
import threading
import webbrowser
from collections import OrderedDict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from simulador_particulas import Simulador, clasificar_los

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DEFAULT_ESCENARIO = BASE_DIR / "escenario_tobalaba.json"
A0_ESCENARIO = BASE_DIR / "escenario_a0_realidad.json"


PRESETS = {
    "normal": {
        "nombre": "Flujo Normal",
        "descripcion": "Demanda equilibrada de valle en el cruce Tobalaba.",
        "cambios": {},
    },
    "hora_punta": {
        "nombre": "Hora Punta (Spillback)",
        "descripcion": "Alta demanda + restricción de salida en Av. Apoquindo.",
        "cambios": {
            "entradas": {
                "Apoquindo_in": 1100,
                "Providencia_in": 1050,
                "Tobalaba_S_in": 920,
            },
            "ocupacion_maxima": {
                "Apoquindo_out": 75,
            },
            "entropia": 0.35,
        },
    },
    "cierre_apoquindo": {
        "nombre": "Bloqueo Salida Apoquindo",
        "descripcion": "Reduce severamente la capacidad de Apoquindo_out (desvío/obra).",
        "cambios": {
            "ocupacion_maxima": {"Apoquindo_out": 36},
        },
    },
    "sin_virajes_tobalaba": {
        "nombre": "Prohibir Virajes Tobalaba",
        "descripcion": "Prohíbe virajes desde Tobalaba N/S hacia Apoquindo y Providencia.",
        "cambios": {
            "rutas": {
                "Tobalaba_S_in": {"Encomenderos_out": 0.65, "Vitacura_out": 0.35, "Apoquindo_out": 0},
            },
        },
    },
}


CSV_FIELDNAMES = [
    "minuto",
    "t_s",
    "tipo_entidad",
    "entidad_id",
    "carriles_totales",
    "carriles_activos",
    "sentido",
    "vehiculos_ahora",
    "velocidad_prom_kmh",
    "cola_actual_m",
    "cola_max_m",
    "cola_prom_m",
    "spillback",
    "demora_prom_s",
    "demora_persona_s",
    "los",
    "completados",
]


class ControladorSimulacion:
    """Envoltorio thread-safe sobre `Simulador` con historial e interpolación."""

    def __init__(self, config: dict, seed: int = 42):
        self.base_config = copy.deepcopy(config)
        self.lock = threading.Lock()
        self.seed = seed
        self.preset_activo = "normal"
        self.escenario_base: dict | None = None
        self.aforos_reales: dict[str, float] = {}
        self.a0_config: dict | None = None
        self.a0_meta: dict = {}
        self.a0_activo: bool = True
        self.sim_a0: Simulador | None = None
        self.prev_vehiculos_a0: dict[int, dict] = {}
        self.historial_a0: list[dict] = []
        self._cargar_a0()
        self._inicializar(seed=seed, preset="normal")

    def _inicializar(self, seed: int, preset: str = "normal"):
        self.seed = int(seed)
        self.preset_activo = preset if preset in PRESETS else "normal"
        self.sim = Simulador(copy.deepcopy(self.base_config), seed=self.seed)
        cambios = PRESETS[self.preset_activo].get("cambios")
        if cambios:
            self.sim.aplicar_cambios(copy.deepcopy(cambios))
        self.prev_vehiculos: dict[int, dict] = {}
        self.historial: list[dict] = []
        self.historial_minuto: list[dict] = []
        self._registrar_historial()
        self._inicializar_a0(seed=self.seed)

    def _capturar_ocultos(self) -> list:
        """Tramos que el ingeniero eliminó (no existen en el sim actual)."""
        base_tramos = set(self.base_config.get("tramos", {}).keys())
        current_tramos = set(self.sim.tramos.keys())
        return list(base_tramos - current_tramos)

    def _capturar_estado_ingeniero(self) -> dict:
        """Captura las intervenciones del ingeniero como dict de cambios."""
        cambios: dict = {}
        cambios["entradas"] = dict(self.sim.entradas)
        cambios["rutas"] = {k: dict(v) for k, v in self.sim.rutas.items()}
        cambios["carriles"] = {
            t: {
                "totales": self.sim.carriles_totales[t],
                "activos": self.sim.carriles_activos[t],
                "sentido": self.sim.sentidos[t],
            }
            for t in self.sim.carriles_totales
        }
        cambios["entropia"] = self.sim.entropia
        cambios["margen_seguridad"] = self.sim.margen
        cambios["probabilidad_tipo"] = dict(self.sim.probabilidad_tipo)
        cambios["ocupacion_maxima"] = dict(self.sim.ocupacion_maxima)
        semaforos: dict = {}
        for n, sem in self.sim.semaforos.items():
            semaforos[n] = {
                "ciclo": sem.ciclo,
                "desfase": sem.desfase,
                "fases": copy.deepcopy(sem.fases),
            }
        cambios["semaforos"] = semaforos
        ocultos = self._capturar_ocultos()
        if ocultos:
            cambios["tramos_ocultos"] = ocultos
        return cambios

    def _cargar_a0(self):
        """Carga el escenario A0 (Realidad Calibrada) desde disco."""
        try:
            with open(A0_ESCENARIO, encoding="utf-8") as f:
                a0 = json.load(f)
        except Exception:
            self.a0_config = None
            self.a0_meta = {}
            return
        if not isinstance(a0, dict):
            self.a0_config = None
            self.a0_meta = {}
            return
        self.a0_config = a0
        cal = a0.get("calibracion_meta") or {}
        self.a0_meta = {
            "nombre": a0.get("nombre", "A0 — Realidad Calibrada"),
            "regimen": cal.get("regimen", ""),
            "seed_estandar": cal.get("seed_estandar", self.seed),
            "warmup_s": cal.get("warmup_s", 0),
            "ventana_evaluacion_s": cal.get("ventana_evaluacion_s", 0),
            "fuente": cal.get("fuente", ""),
        }

    def _inicializar_a0(self, seed: int):
        """Crea el simulador A0 (baseline) desde t=0 con la misma semilla."""
        if not self.a0_config:
            self.sim_a0 = None
            self.historial_a0 = []
            return
        sim_a0 = Simulador(copy.deepcopy(self.a0_config), seed=int(seed))
        probs = self.a0_config.get("probabilidad_tipo")
        if isinstance(probs, dict) and probs:
            try:
                sim_a0.aplicar_cambios({"probabilidad_tipo": dict(probs)})
            except Exception:
                pass
        self.sim_a0 = sim_a0
        self.prev_vehiculos_a0 = {}
        self.historial_a0 = []
        self._registrar_historial_a0()

    def _registrar_historial_a0(self):
        if not self.sim_a0:
            return
        met = self.sim_a0.metricas()
        cola_total = sum(
            self.sim_a0.cola_metros(t)
            for t, spec in self.sim_a0.tramos.items()
            if spec.get("hasta") in self.sim_a0.semaforos
        )
        self.historial_a0.append({
            "t": self.sim_a0.t,
            "completados": met["completados"],
            "en_red": met["pendientes_en_red"],
            "demora": met["demora_prom_s_por_vehiculo"],
            "cola_total": round(cola_total, 1),
        })
        if len(self.historial_a0) > 180:
            self.historial_a0 = self.historial_a0[-180:]

    def comparar_a0(self, activo: bool) -> dict:
        """Activa/desactiva el modo comparación con A0."""
        with self.lock:
            activo = bool(activo)
            if activo:
                if not self.a0_config:
                    raise ValueError("Escenario A0 no disponible (escenario_a0_realidad.json).")
                # Captura las intervenciones del ingeniero para reaplicarlas tras el reinicio
                cambios_ingeniero = self._capturar_estado_ingeniero()
                # Reinicia la simulación principal para comparar sobre la misma ventana
                self._inicializar(seed=self.seed, preset=self.preset_activo)
                if cambios_ingeniero:
                    try:
                        self.sim.aplicar_cambios(cambios_ingeniero)
                    except Exception:
                        pass
                self._inicializar_a0(seed=self.seed)
                self.a0_activo = True
            else:
                self.a0_activo = False
                self.sim_a0 = None
                self.historial_a0 = []
            return self._snapshot_unlocked()

    def _capturar_previos(self):
        self.prev_vehiculos = {
            v.id: {
                "tramo": v.tramo,
                "carril": v.carril,
                "progreso": v.pos / max(self.sim.tramos[v.tramo]["largo"], 1.0),
                "crossing_progreso": (
                    min(1.0, max(0.0, float(v.crossing["dist"]) / max(float(v.crossing["total_dist"]), 1.0)))
                    if v.crossing is not None
                    else None
                ),
            }
            for v in self.sim.vehiculos
        }

    def _capturar_previos_a0(self):
        if self.sim_a0 is None:
            self.prev_vehiculos_a0 = {}
            return
        self.prev_vehiculos_a0 = {
            v.id: {
                "tramo": v.tramo,
                "carril": v.carril,
                "progreso": v.pos / max(self.sim_a0.tramos[v.tramo]["largo"], 1.0),
                "crossing_progreso": (
                    min(1.0, max(0.0, float(v.crossing["dist"]) / max(float(v.crossing["total_dist"]), 1.0)))
                    if v.crossing is not None
                    else None
                ),
            }
            for v in self.sim_a0.vehiculos
        }

    def _registrar_historial(self):
        met = self.sim.metricas()
        cola_total = sum(
            self.sim.cola_metros(t)
            for t, spec in self.sim.tramos.items()
            if spec.get("hasta") in self.sim.semaforos
        )
        self.historial.append({
            "t": self.sim.t,
            "completados": met["completados"],
            "en_red": met["pendientes_en_red"],
            "demora": met["demora_prom_s_por_vehiculo"],
            "cola_total": round(cola_total, 1),
        })
        if len(self.historial) > 180:
            self.historial = self.historial[-180:]

    def _construir_filas_minuto(
        self,
        sim_obj: Simulador | None = None,
        met_obj: dict | None = None,
    ) -> list[dict]:
        s = sim_obj or self.sim
        met = met_obj or s.metricas()
        t_s = s.t
        minuto = int(math.ceil(t_s / 60.0)) if t_s > 0 else 0
        filas: list[dict] = []

        for tramo_id, c in met["por_calle"].items():
            vs_t = [v for v in s.vehiculos if v.tramo == tramo_id]
            dem_t = (
                sum(max(0.0, v.tiempo_viaje - v.tiempo_libre) for v in vs_t) / len(vs_t)
                if vs_t else 0.0
            )
            pers_t = sum(v.ocupacion for v in vs_t)
            dem_p = (
                sum(max(0.0, v.tiempo_viaje - v.tiempo_libre) * v.ocupacion for v in vs_t) / pers_t
                if pers_t > 0 else 0.0
            )
            filas.append({
                "minuto": minuto,
                "t_s": t_s,
                "tipo_entidad": "tramo",
                "entidad_id": tramo_id,
                "carriles_totales": c["carriles_totales"],
                "carriles_activos": c["carriles_activos"],
                "sentido": c["sentido"],
                "vehiculos_ahora": c["vehiculos_ahora"],
                "velocidad_prom_kmh": c["velocidad_prom_kmh"],
                "cola_actual_m": c["cola_actual_m"],
                "cola_max_m": c["cola_max_m"],
                "cola_prom_m": c["cola_prom_m"],
                "spillback": 1 if c["spillback"] else 0,
                "demora_prom_s": round(dem_t, 1),
                "demora_persona_s": round(dem_p, 1),
                "los": clasificar_los(dem_t),
                "completados": met["completados"],
            })

        for nodo, inter in met.get("intersecciones", {}).items():
            filas.append({
                "minuto": minuto,
                "t_s": t_s,
                "tipo_entidad": "interseccion",
                "entidad_id": nodo,
                "carriles_totales": "",
                "carriles_activos": "",
                "sentido": "",
                "vehiculos_ahora": met["pendientes_en_red"],
                "velocidad_prom_kmh": met["velocidad_prom_kmh"],
                "cola_actual_m": inter["cola_total_m"],
                "cola_max_m": "",
                "cola_prom_m": "",
                "spillback": inter["spillback_count"],
                "demora_prom_s": inter["demora_prom_s"],
                "demora_persona_s": met["demora_prom_s_por_persona"],
                "los": inter["los"],
                "completados": met["completados"],
            })
        return filas

    def _registrar_minuto(self):
        self.historial_minuto.extend(self._construir_filas_minuto())

    def exportar_csv(self) -> str:
        with self.lock:
            filas = list(self.historial_minuto)
            ultimo_t = filas[-1]["t_s"] if filas else None
            if (not filas) or (self.sim.t > 0 and ultimo_t != self.sim.t):
                filas.extend(self._construir_filas_minuto())
            buf = io.StringIO()
            writer = csv.DictWriter(buf, fieldnames=CSV_FIELDNAMES)
            writer.writeheader()
            writer.writerows(filas)
            return buf.getvalue()

    def _resumen_base_desde(self, sim_obj: Simulador, preset_nombre: str, etiqueta: str) -> dict:
        met = sim_obj.metricas()
        cola_total = sum(
            sim_obj.cola_metros(t)
            for t, spec in sim_obj.tramos.items()
            if spec.get("hasta") in sim_obj.semaforos
        )
        return {
            "etiqueta": etiqueta or f"Base ({preset_nombre})",
            "t": sim_obj.t,
            "seed": self.seed,
            "preset": preset_nombre,
            "demora_prom_s": met["demora_prom_s_por_vehiculo"],
            "velocidad_prom_kmh": met["velocidad_prom_kmh"],
            "cola_total_m": round(cola_total, 1),
            "tiempo_persona_s": met["tiempo_viaje_prom_s_por_persona"],
            "demora_persona_s": met["demora_prom_s_por_persona"],
            "completados": met["completados"],
            "los": met["los_global"],
        }

    def guardar_base(self, pasos: int = 0, etiqueta: str = "") -> dict:
        with self.lock:
            pasos_int = int(pasos or 0)
            if pasos_int > 0 or self.sim.t == 0:
                n_pasos = max(60, min(pasos_int if pasos_int > 0 else 120, 1800))
                sim_base = Simulador(copy.deepcopy(self.base_config), seed=self.seed)
                cambios = PRESETS[self.preset_activo].get("cambios")
                if cambios:
                    sim_base.aplicar_cambios(copy.deepcopy(cambios))
                sim_base.correr(n_pasos)
                self.escenario_base = self._resumen_base_desde(
                    sim_base, self.preset_activo, etiqueta or f"Base fija ({n_pasos}s)"
                )
            else:
                self.escenario_base = self._resumen_base_desde(
                    self.sim, self.preset_activo, etiqueta or f"Snapshot actual ({self.sim.t}s)"
                )
            return self._snapshot_unlocked()

    def borrar_base(self) -> dict:
        with self.lock:
            self.escenario_base = None
            return self._snapshot_unlocked()

    def cargar_aforos(self, payload: dict) -> dict:
        with self.lock:
            if payload.get("limpiar"):
                self.aforos_reales = {}
                return self._snapshot_unlocked()

            nuevos: dict[str, float] = {}
            if isinstance(payload.get("aforos"), dict):
                for k, val in payload["aforos"].items():
                    if k in self.sim.tramos and not self.sim._es_tramo_ruta_cruce(k):
                        nuevos[k] = max(0.0, float(val))
            elif isinstance(payload.get("csv"), str):
                raw_csv = payload["csv"].strip()
                if raw_csv:
                    lines = [ln for ln in raw_csv.splitlines() if ln.strip()]
                    delim = ";" if (lines and lines[0].count(";") > lines[0].count(",")) else ","
                    reader = csv.reader(lines, delimiter=delim)
                    rows = list(reader)
                    if rows:
                        head = [c.strip().lower() for c in rows[0]]
                        tramo_cols = ("tramo", "calle", "id", "acceso", "street")
                        val_cols = ("flujo_veh_h", "aforo", "conteo", "veh_h", "flujo", "valor", "count")
                        idx_t = next((i for i, h in enumerate(head) if h in tramo_cols), None)
                        idx_v = next((i for i, h in enumerate(head) if h in val_cols), None)
                        data_rows = rows[1:] if (idx_t is not None and idx_v is not None) else rows
                        if idx_t is None or idx_v is None:
                            idx_t, idx_v = 0, 1
                        for row in data_rows:
                            if len(row) <= max(idx_t, idx_v):
                                continue
                            k = row[idx_t].strip()
                            if k in self.sim.tramos and not self.sim._es_tramo_ruta_cruce(k):
                                try:
                                    nuevos[k] = max(0.0, float(row[idx_v].strip()))
                                except ValueError:
                                    continue

            if not nuevos:
                raise ValueError("No se encontraron tramos válidos en los aforos.")
            self.aforos_reales = nuevos
            return self._snapshot_unlocked()

    def _calcular_geh(self, met: dict) -> dict | None:
        if not self.aforos_reales:
            return None
        filas = []
        calibrados = 0
        suma_geh = 0.0
        for tramo, real_c in self.aforos_reales.items():
            sim_m = float(met["por_calle"].get(tramo, {}).get("flujo_sim_veh_h", 0.0))
            if sim_m + real_c <= 0:
                geh = 0.0
            else:
                geh = math.sqrt(2.0 * ((sim_m - real_c) ** 2) / (sim_m + real_c))
            if geh < 5.0:
                estado = "calibrado"
                calibrados += 1
            elif geh < 10.0:
                estado = "aceptable"
            else:
                estado = "descalibrado"
            suma_geh += geh
            filas.append({
                "tramo": tramo,
                "aforo_real": round(real_c, 1),
                "flujo_sim": round(sim_m, 1),
                "geh": round(geh, 2),
                "estado": estado,
            })
        n = max(len(filas), 1)
        geh_prom = suma_geh / n
        pct_cal = (calibrados / n) * 100.0
        if geh_prom < 5.0 and pct_cal >= 85.0:
            estado_global = "calibrado"
        elif geh_prom < 10.0:
            estado_global = "aceptable"
        else:
            estado_global = "descalibrado"
        return {
            "geh_promedio": round(geh_prom, 2),
            "pct_calibrado": round(pct_cal, 1),
            "estado_global": estado_global,
            "filas": filas,
        }

    def step(self, pasos: int = 1) -> dict:
        pasos = max(1, min(int(pasos), 30))
        with self.lock:
            for i in range(pasos):
                if i == pasos - 1:
                    self._capturar_previos()
                    self._capturar_previos_a0()
                self.sim.paso()
                self._registrar_historial()
                if self.sim.t > 0 and self.sim.t % 60 == 0:
                    self._registrar_minuto()
                if self.sim_a0 is not None:
                    self.sim_a0.paso()
                    self._registrar_historial_a0()
            return self._snapshot_unlocked()

    def aplicar_cambios(self, cambios: dict) -> dict:
        with self.lock:
            self.sim.aplicar_cambios(cambios)
            return self._snapshot_unlocked()

    def reset(self, seed: int | None = None, preset: str | None = None) -> dict:
        with self.lock:
            nueva_seed = self.seed if seed is None else int(seed)
            nuevo_preset = self.preset_activo if preset is None else preset
            self._inicializar(seed=nueva_seed, preset=nuevo_preset)
            if self.a0_activo:
                self._inicializar_a0(seed=nueva_seed)
            return self._snapshot_unlocked()

    def snapshot(self) -> dict:
        with self.lock:
            return self._snapshot_unlocked()

    def config_publica(self) -> dict:
        with self.lock:
            cfg = copy.deepcopy(self.base_config)
            cfg["presets"] = {
                k: {"nombre": v["nombre"], "descripcion": v["descripcion"]}
                for k, v in PRESETS.items()
            }
            return cfg

    def _estado_semaforos_a0(self) -> dict:
        """Estado de semáforos del simulador A0."""
        if not self.sim_a0:
            return {}
        res = {}
        t = self.sim_a0.t
        for nombre, sem in self.sim_a0.semaforos.items():
            info = sem.fase_activa(t)
            r = float(info["restante_s"])
            restante_s = int(r) if r.is_integer() else round(r, 1)
            estado_tramos = {}
            for tramo_id, spec in self.sim_a0.tramos.items():
                if spec.get("hasta") == nombre:
                    estado_tramos[tramo_id] = sem.estado(t, tramo_id)
            res[nombre] = {
                "ciclo": sem.ciclo,
                "desfase": sem.desfase,
                "tt": info["tt"],
                "fase_idx": info["fase_idx"],
                "estado_fase": info["estado"],
                "fase_etiqueta": info["etiqueta"],
                "restante_s": restante_s,
                "ejes_verdes": list(info["ejes_in"]),
                "estado_tramos": estado_tramos,
                "fases": copy.deepcopy(sem.fases),
            }
        return res

    def _estado_semaforos(self) -> dict:
        res = {}
        t = self.sim.t
        for nombre, sem in self.sim.semaforos.items():
            info = sem.fase_activa(t)
            r = float(info["restante_s"])
            restante_s = int(r) if r.is_integer() else round(r, 1)

            estado_tramos = {}
            for tramo_id, spec in self.sim.tramos.items():
                if spec.get("hasta") == nombre:
                    estado_tramos[tramo_id] = sem.estado(t, tramo_id)

            res[nombre] = {
                "ciclo": sem.ciclo,
                "desfase": sem.desfase,
                "tt": info["tt"],
                "fase_idx": info["fase_idx"],
                "estado_fase": info["estado"],
                "fase_etiqueta": info["etiqueta"],
                "restante_s": restante_s,
                "ejes_verdes": list(info["ejes_in"]),
                "estado_tramos": estado_tramos,
                "fases": copy.deepcopy(sem.fases),
            }
        return res

    def _serializar_vehiculos(self, sim_obj, prev_map=None) -> list:
        """Serializa los vehículos de un simulador (main o A0) para el snapshot."""
        met = sim_obj.metricas()
        tiempos_cruce = sim_obj.tiempos_estimados_cruce()
        prev_map = prev_map or {}
        vehiculos = []
        for v in sim_obj.vehiculos:
            largo = max(sim_obj.tramos[v.tramo]["largo"], 1.0)
            progreso = min(1.0, max(0.0, v.pos / largo))
            prev = prev_map.get(v.id)
            est = tiempos_cruce.get(v.id, {})
            crossing_info = None
            if v.crossing is not None:
                c_total = max(float(v.crossing["total_dist"]), 1.0)
                c_dist = float(v.crossing["dist"])
                crossing_info = {
                    "destino": v.crossing["destino"],
                    "carril_destino": int(v.crossing.get("carril_destino", 0)),
                    "dist": round(c_dist, 2),
                    "total_dist": round(c_total, 2),
                    "progreso": round(min(1.0, max(0.0, c_dist / c_total)), 4),
                }
            prev_tramo_val = (
                prev["tramo"]
                if (prev and prev["tramo"] in sim_obj.tramos)
                else v.tramo
            )
            prev_prog_val = (
                round(prev["progreso"], 4)
                if (prev and prev["tramo"] in sim_obj.tramos)
                else round(progreso, 4)
            )
            prev_carril_val = (
                prev["carril"]
                if (prev and prev["tramo"] in sim_obj.tramos)
                else v.carril
            )
            vehiculos.append({
                "id": v.id,
                "tipo": v.tipo,
                "radio": v.radio,
                "tramo": v.tramo,
                "carril": v.carril,
                "ocupacion": v.ocupacion,
                "origen_tramo": v.origen_tramo,
                "pos": round(v.pos, 2),
                "largo": largo,
                "progreso": round(progreso, 4),
                "vel": round(v.vel, 2),
                "vel_kmh": round(v.vel * 3.6, 1),
                "ruta": v.ruta,
                "crossing": crossing_info,
                "prev_tramo": prev_tramo_val,
                "prev_carril": prev_carril_val,
                "prev_progreso": prev_prog_val,
                "prev_crossing_progreso": (
                    round(prev["crossing_progreso"], 4)
                    if prev and prev.get("crossing_progreso") is not None
                    else 0.0
                ),
                "tiempo_viaje": v.tiempo_viaje,
                "tiempo_estimado_cruce_s": est.get("tiempo_estimado_cruce_s"),
                "demora_semaforo_s": est.get("demora_semaforo_s"),
            })
        return vehiculos

    def _snapshot_unlocked(self) -> dict:
        met = self.sim.metricas()
        for tramo_id in self.sim.tramos:
            if tramo_id in met["por_calle"]:
                met["por_calle"][tramo_id]["cola_actual_m"] = round(
                    self.sim.cola_metros(tramo_id), 1
                )

        tramos_estado = {
            t: {
                "carriles_totales": self.sim.carriles_totales.get(t, 1),
                "carriles_activos": self.sim.carriles_activos.get(t, 1),
                "sentido": self.sim.sentidos.get(t, "normal"),
                "largo": float(spec["largo"]),
            }
            for t, spec in self.sim.tramos.items()
        }

        tiempos_cruce = self.sim.tiempos_estimados_cruce()

        vehiculos = []
        for v in self.sim.vehiculos:
            largo = max(self.sim.tramos[v.tramo]["largo"], 1.0)
            progreso = min(1.0, max(0.0, v.pos / largo))
            prev = self.prev_vehiculos.get(v.id)
            est = tiempos_cruce.get(v.id, {})
            crossing_info = None
            if v.crossing is not None:
                c_total = max(float(v.crossing["total_dist"]), 1.0)
                c_dist = float(v.crossing["dist"])
                crossing_info = {
                    "destino": v.crossing["destino"],
                    "carril_destino": int(v.crossing.get("carril_destino", 0)),
                    "dist": round(c_dist, 2),
                    "total_dist": round(c_total, 2),
                    "progreso": round(min(1.0, max(0.0, c_dist / c_total)), 4),
                }
            prev_tramo_val = (
                prev["tramo"]
                if (prev and prev["tramo"] in self.sim.tramos)
                else v.tramo
            )
            prev_prog_val = (
                round(prev["progreso"], 4)
                if (prev and prev["tramo"] in self.sim.tramos)
                else round(progreso, 4)
            )
            prev_carril_val = (
                prev["carril"]
                if (prev and prev["tramo"] in self.sim.tramos)
                else v.carril
            )
            vehiculos.append({
                "id": v.id,
                "tipo": v.tipo,
                "radio": v.radio,
                "tramo": v.tramo,
                "carril": v.carril,
                "ocupacion": v.ocupacion,
                "origen_tramo": v.origen_tramo,
                "pos": round(v.pos, 2),
                "largo": largo,
                "progreso": round(progreso, 4),
                "vel": round(v.vel, 2),
                "vel_kmh": round(v.vel * 3.6, 1),
                "ruta": v.ruta,
                "crossing": crossing_info,
                "prev_tramo": prev_tramo_val,
                "prev_carril": prev_carril_val,
                "prev_progreso": prev_prog_val,
                "prev_crossing_progreso": (
                    round(prev["crossing_progreso"], 4)
                    if prev and prev.get("crossing_progreso") is not None
                    else 0.0
                ),
                "tiempo_viaje": v.tiempo_viaje,
                "tiempo_estimado_cruce_s": est.get("tiempo_estimado_cruce_s"),
                "demora_semaforo_s": est.get("demora_semaforo_s"),
            })

        return {
            "t": self.sim.t,
            "seed": self.seed,
            "preset": self.preset_activo,
            "entropia": round(self.sim.entropia, 3),
            "margen_seguridad": round(self.sim.margen, 2),
            "vehiculos": vehiculos,
            "semaforos": self._estado_semaforos(),
            "metricas": met,
            "historial": self.historial,
            "entradas_actuales": dict(self.sim.entradas),
            "ocupacion_maxima": dict(self.sim.ocupacion_maxima),
            "rutas_actuales": {k: dict(v) for k, v in self.sim.rutas.items()},
            "tramos_estado": tramos_estado,
            "probabilidad_tipo": dict(self.sim.probabilidad_tipo),
            "escenario_base": self.escenario_base,
            "calibracion_geh": self._calcular_geh(met),
            "ondas": self.sim.ondas(),
            "minutos_registrados": len({r["minuto"] for r in self.historial_minuto}),
            "a0_activo": self.a0_activo,
            "a0_t": (self.sim_a0.t if self.sim_a0 is not None else 0),
            "historial_a0": self.historial_a0,
            "metricas_a0": (self.sim_a0.metricas() if self.sim_a0 is not None else None),
            "ondas_a0": (self.sim_a0.ondas() if self.sim_a0 is not None else None),
            "a0_meta": self.a0_meta,
            "a0_vehiculos": (self._serializar_vehiculos(self.sim_a0, self.prev_vehiculos_a0) if self.sim_a0 is not None else []),
            "a0_geometria": (copy.deepcopy(self.a0_config.get("geometria")) if self.a0_config else None),
            "a0_config": (copy.deepcopy(self.a0_config) if self.a0_config else None),
            "a0_semaforos": self._estado_semaforos_a0(),
            "a0_tramos_estado": ({
                t: {
                    "carriles_totales": self.sim_a0.carriles_totales.get(t, 1),
                    "carriles_activos": self.sim_a0.carriles_activos.get(t, 1),
                    "sentido": self.sim_a0.sentidos.get(t, "normal"),
                    "largo": float(spec["largo"]),
                }
                for t, spec in self.sim_a0.tramos.items()
            } if self.sim_a0 is not None else {}),
        }


class GestorSesiones:
    """Mantiene una instancia independiente de `ControladorSimulacion` por navegador (`X-Session-Id`)."""

    def __init__(self, config: dict, seed: int = 42, max_sesiones: int = 24):
        self.base_config = copy.deepcopy(config)
        self.seed = int(seed)
        self.max_sesiones = max_sesiones
        self.lock = threading.Lock()
        self.sesiones: OrderedDict[str, ControladorSimulacion] = OrderedDict()

    def obtener(self, sid: str | None) -> ControladorSimulacion:
        clave = (sid or "default").strip()[:64] or "default"
        with self.lock:
            ctrl = self.sesiones.get(clave)
            if ctrl is not None:
                self.sesiones.move_to_end(clave)
                return ctrl
            ctrl = ControladorSimulacion(config=self.base_config, seed=self.seed)
            self.sesiones[clave] = ctrl
            while len(self.sesiones) > self.max_sesiones:
                self.sesiones.popitem(last=False)
            return ctrl


def crear_handler(gestor: GestorSesiones | ControladorSimulacion):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _ctrl(self) -> ControladorSimulacion:
            if isinstance(gestor, ControladorSimulacion):
                return gestor
            return gestor.obtener(self.headers.get("X-Session-Id"))

        def log_message(self, format, *args):
            # Silencia logs por frame para mantener consola limpia
            pass

        def _cors_headers(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Session-Id")

        def do_OPTIONS(self):
            self.send_response(204)
            self._cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send_json(self, payload: dict, status: int = 200):
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self._cors_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _send_csv(self, csv_text: str, filename: str = "metricas_tobalaba.csv"):
            data = csv_text.encode("utf-8")
            self.send_response(200)
            self._cors_headers()
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _send_file(self, path: Path):
            if not path.exists() or not path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "Archivo no encontrado")
                return
            ctype, _ = mimetypes.guess_type(str(path))
            if path.suffix == ".html":
                ctype = "text/html; charset=utf-8"
            elif path.suffix == ".js":
                ctype = "application/javascript; charset=utf-8"
            elif path.suffix == ".css":
                ctype = "text/css; charset=utf-8"
            elif ctype is None:
                ctype = "application/octet-stream"
            data = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self._cors_headers()
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self) -> dict:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            if not raw:
                return {}
            return json.loads(raw.decode("utf-8"))

        def do_GET(self):
            parsed = urlparse(self.path)
            path = unquote(parsed.path)

            if path == "/" or path == "/index.html":
                self._send_file(STATIC_DIR / "index.html")
                return

            if path.startswith("/static/"):
                rel = path[len("/static/"):]
                target = (STATIC_DIR / rel).resolve()
                if not target.is_relative_to(STATIC_DIR.resolve()):
                    self.send_error(HTTPStatus.FORBIDDEN, "Acceso denegado")
                    return
                self._send_file(target)
                return

            ctrl = self._ctrl()
            if path == "/api/config":
                self._send_json(ctrl.config_publica())
                return

            if path == "/api/estado":
                self._send_json(ctrl.snapshot())
                return

            if path == "/api/exportar_csv":
                self._send_csv(ctrl.exportar_csv())
                return

            self.send_error(HTTPStatus.NOT_FOUND, "Ruta no encontrada")

        def do_POST(self):
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json({"error": f"JSON inválido: {exc}"}, status=400)
                return

            ctrl = self._ctrl()
            try:
                if path == "/api/step":
                    pasos = body.get("pasos", 1)
                    self._send_json(ctrl.step(pasos=pasos))
                    return

                if path == "/api/cambios":
                    self._send_json(ctrl.aplicar_cambios(body))
                    return

                if path == "/api/reset":
                    seed = body.get("seed")
                    preset = body.get("preset")
                    self._send_json(ctrl.reset(seed=seed, preset=preset))
                    return

                if path == "/api/guardar_base":
                    pasos = body.get("pasos", 0)
                    etiqueta = body.get("etiqueta", "")
                    self._send_json(ctrl.guardar_base(pasos=pasos, etiqueta=etiqueta))
                    return

                if path == "/api/borrar_base":
                    self._send_json(ctrl.borrar_base())
                    return

                if path == "/api/aforos":
                    self._send_json(ctrl.cargar_aforos(body))
                    return

                if path == "/api/comparar_a0":
                    activo = bool(body.get("activo", True))
                    self._send_json(ctrl.comparar_a0(activo))
                    return
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=400)
                return

            self.send_error(HTTPStatus.NOT_FOUND, "Endpoint no encontrado")

    return Handler


def main(argv=None):
    env_port = os.environ.get("PORT")
    default_port = int(env_port) if env_port else 8000
    default_host = os.environ.get("HOST", "0.0.0.0" if env_port else "127.0.0.1")

    ap = argparse.ArgumentParser(description="Visualizador web del simulador de partículas viales")
    ap.add_argument("--host", default=default_host, help=f"Host de escucha (default: {default_host})")
    ap.add_argument("--port", type=int, default=default_port, help=f"Puerto HTTP (default: {default_port})")
    ap.add_argument("--escenario", default=str(DEFAULT_ESCENARIO), help="Ruta al escenario JSON")
    ap.add_argument("--seed", type=int, default=42, help="Semilla inicial de simulación")
    ap.add_argument("--no-browser", action="store_true", help="No abrir navegador automáticamente")
    args = ap.parse_args(argv)

    with open(args.escenario, encoding="utf-8") as f:
        config = json.load(f)

    gestor = GestorSesiones(config=config, seed=args.seed)
    server = ThreadingHTTPServer((args.host, args.port), crear_handler(gestor))
    url = f"http://{args.host}:{args.port}"
    print(f"Gemelo Digital Cruce Tobalaba corriendo en {url}", flush=True)

    if not args.no_browser and not env_port and args.host in ("127.0.0.1", "localhost"):
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServidor detenido.", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
