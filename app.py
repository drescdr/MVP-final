#!/usr/bin/env python3
"""
GEMELO DIGITAL URBANO — MVP PRODUCTO FINAL (VISTA DUAL SINCRONIZADA A0 vs. SIMULADO)
Hack Infra Futuro 2026 — Cruce Av. Apoquindo / Providencia / Tobalaba (MUT, Santiago)

Arquitectura Dual-Engine Lockstep (stdlib pura, latencia < 2 ms/tick):
  - Estado inicial: corre únicamente `A0` (Realidad Calibrada MUT 13:00–18:00, GEH=0.57).
  - Al primer cambio del usuario: activa `dual_activo=True`, clona `A0` en el instante
    exacto `t` (o desde `t=0` con idéntica semilla CRN) y aplica la intervención vial
    solo en `sim_prop`, avanzando ambos motores sincronizados en cada tick.
  - Calcula en vivo los 6 KPIs oficiales, deltas coloreados, ondas a nodos adyacentes
    (`ondas.py`) y el veredicto automático anti-"Taco Trasladado".

Ejecución:
    python app.py
Opciones:
    python app.py --port 8000 --seed 42 --no-browser
"""

from __future__ import annotations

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
A0_ESCENARIO_PATH = BASE_DIR / "escenario_a0_realidad.json"
FALLBACK_ESCENARIO_PATH = BASE_DIR / "escenario_tobalaba.json"
CONTRATO_A0_PATH = BASE_DIR / "contrato_comparacion_a0.json"
DATA_FINAL_OBS_PATH = BASE_DIR / "data_final" / "flujos_mut_observados.json"
MONITOR_COMP_PATH = BASE_DIR / "resultados" / "comparacion_real_vs_simulado.json"


# Propuestas de intervención listas para 1 clic en demo (todas bajo Ceteris Paribus:
# mantienen 100% intactos los flujos vehiculares y composición real de A0).
PROPUESTAS_DEMO = {
    "ciclo_agil_uoct": {
        "nombre": "A1 · Ciclo Ágil UOCT (62s)",
        "tag": "Optimización Semafórica",
        "descripcion": "Reduce el ciclo de 74s a 62s (36s Apoquindo-Providencia / 16s Tobalaba) manteniendo demanda A0 idéntica.",
        "cambios": {
            "semaforos": {
                "CRUCE_TOBALABA": {
                    "ciclo": 62,
                    "desfase": 0,
                    "fases": [
                        {
                            "ejes_in": ["Apoquindo_in", "Providencia_in"],
                            "dur_verde": 36,
                            "dur_amarillo": 3,
                            "dur_todo_rojo": 2,
                            "etiqueta": "Av. Apoquindo ↔ Av. Nueva Providencia",
                        },
                        {
                            "ejes_in": ["Tobalaba_S_in"],
                            "dur_verde": 16,
                            "dur_amarillo": 3,
                            "dur_todo_rojo": 2,
                            "etiqueta": "Av. Tobalaba (Sur → Norte)",
                        },
                    ],
                }
            }
        },
    },
    "cierre_pista_apoquindo": {
        "nombre": "A2 · Obra: Cierre 1 Pista Apoquindo",
        "tag": "Reducción de Capacidad",
        "descripcion": "Cierra 1 de las 3 pistas de Av. Apoquindo entrada (3 → 2 carriles) por obra vial.",
        "cambios": {
            "carriles": {
                "Apoquindo_in": {"totales": 3, "activos": 2, "sentido": "normal"}
            }
        },
    },
    "desbalance_extremo": {
        "nombre": "A3 · Desbalance 66s / 10s (Taco Trasladado)",
        "tag": "Caso Veto Anti-Spillback",
        "descripcion": "Prioriza agresivamente Apoquindo (66s) recortando Tobalaba a 10s: baja demora central pero traslada congestión a Tobalaba.",
        "cambios": {
            "semaforos": {
                "CRUCE_TOBALABA": {
                    "ciclo": 86,
                    "desfase": 0,
                    "fases": [
                        {
                            "ejes_in": ["Apoquindo_in", "Providencia_in"],
                            "dur_verde": 66,
                            "dur_amarillo": 3,
                            "dur_todo_rojo": 2,
                            "etiqueta": "Av. Apoquindo ↔ Av. Nueva Providencia",
                        },
                        {
                            "ejes_in": ["Tobalaba_S_in"],
                            "dur_verde": 10,
                            "dur_amarillo": 3,
                            "dur_todo_rojo": 2,
                            "etiqueta": "Av. Tobalaba (Sur → Norte)",
                        },
                    ],
                }
            }
        },
    },
    "prohibir_virajes_tobalaba": {
        "nombre": "A4 · Prohibir Virajes Tobalaba→Apoquindo",
        "tag": "Gestión de Virajes",
        "descripcion": "Prohíbe viraje desde Tobalaba Sur hacia Apoquindo Oriente, renormalizando rutas hacia Poniente y Norte.",
        "cambios": {
            "rutas": {
                "Tobalaba_S_in": {
                    "Providencia_out": 0.50,
                    "Vitacura_out": 0.40,
                    "Encomenderos_out": 0.10,
                    "Apoquindo_out": 0.0,
                }
            }
        },
    },
    "bloqueo_salida_providencia": {
        "nombre": "A5 · Restricción Salida Providencia (Spillback)",
        "tag": "Bloqueo Aguas Abajo",
        "descripcion": "Reduce capacidad de descarga en Providencia_out (obra/incidente aguas abajo), provocando bloqueo hacia atrás.",
        "cambios": {
            "carriles": {
                "Providencia_out": {"totales": 4, "activos": 1, "sentido": "normal"}
            },
            "ocupacion_maxima": {"Providencia_out": 60},
        },
    },
}


def _read_json_if_exists(path: Path) -> dict | None:
    if not path.exists():
        return None
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _capturar_previos_sim(sim: Simulador) -> dict[int, dict]:
    return {
        v.id: {
            "tramo": v.tramo,
            "carril": v.carril,
            "progreso": v.pos / max(sim.tramos[v.tramo]["largo"], 1.0),
            "crossing_progreso": (
                min(1.0, max(0.0, float(v.crossing["dist"]) / max(float(v.crossing["total_dist"]), 1.0)))
                if v.crossing is not None
                else None
            ),
        }
        for v in sim.vehiculos
    }


def _estado_semaforos_sim(sim: Simulador) -> dict:
    res = {}
    t = sim.t
    for nombre, sem in sim.semaforos.items():
        info = sem.fase_activa(t)
        r = float(info["restante_s"])
        restante_s = int(r) if r.is_integer() else round(r, 1)
        estado_tramos = {}
        for tramo_id, spec in sim.tramos.items():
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


def _calcular_geh_sim(met: dict, aforos_reales: dict[str, float]) -> dict | None:
    if not aforos_reales:
        return None
    filas = []
    calibrados = 0
    suma_geh = 0.0
    for tramo, real_c in aforos_reales.items():
        sim_m = float(met["por_calle"].get(tramo, {}).get("flujo_sim_veh_h", 0.0))
        geh = 0.0 if (sim_m + real_c) <= 0 else math.sqrt(2.0 * ((sim_m - real_c) ** 2) / (sim_m + real_c))
        if geh < 5.0:
            estado = "calibrado"
            calibrados += 1
        elif geh < 10.0:
            estado = "aceptable"
        else:
            estado = "descalibrado"
        err_pct = round(((sim_m - real_c) / real_c) * 100.0, 1) if real_c > 0 else 0.0
        suma_geh += geh
        filas.append({
            "tramo": tramo,
            "aforo_real": round(real_c, 1),
            "flujo_sim": round(sim_m, 1),
            "error_pct": err_pct,
            "geh": round(geh, 2),
            "estado": estado,
        })
    n = max(len(filas), 1)
    geh_prom = suma_geh / n
    pct_cal = (calibrados / n) * 100.0
    estado_global = (
        "calibrado" if (geh_prom < 5.0 and pct_cal >= 85.0)
        else ("aceptable" if geh_prom < 10.0 else "descalibrado")
    )
    return {
        "geh_promedio": round(geh_prom, 2),
        "pct_calibrado": round(pct_cal, 1),
        "estado_global": estado_global,
        "filas": filas,
    }


def _vel_media_viaje_od(met: dict) -> float:
    od_vals = list(met.get("tiempos_od", {}).values())
    tot_n = sum(o["n"] for o in od_vals)
    if tot_n > 0:
        return round(sum(o["vel_prom_kmh"] * o["n"] for o in od_vals) / tot_n, 1)
    return round(float(met.get("velocidad_prom_kmh", 0.0)), 1)


def _snapshot_sim(
    sim: Simulador,
    prev_vehiculos: dict[int, dict],
    historial: list[dict],
    aforos_reales: dict[str, float],
    etiqueta: str,
) -> dict:
    met = sim.metricas()
    ond = sim.ondas()
    for tramo_id in sim.tramos:
        if tramo_id in met["por_calle"]:
            met["por_calle"][tramo_id]["cola_actual_m"] = round(sim.cola_metros(tramo_id), 1)

    tramos_estado = {
        t: {
            "carriles_totales": sim.carriles_totales.get(t, 1),
            "carriles_activos": sim.carriles_activos.get(t, 1),
            "sentido": sim.sentidos.get(t, "normal"),
            "largo": float(spec["largo"]),
        }
        for t, spec in sim.tramos.items()
    }

    tiempos_cruce = sim.tiempos_estimados_cruce()
    vehiculos = []
    for v in sim.vehiculos:
        largo = max(sim.tramos[v.tramo]["largo"], 1.0)
        progreso = min(1.0, max(0.0, v.pos / largo))
        prev = prev_vehiculos.get(v.id)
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
        prev_ok = bool(prev and prev["tramo"] in sim.tramos)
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
            "prev_tramo": prev["tramo"] if prev_ok else v.tramo,
            "prev_carril": prev["carril"] if prev_ok else v.carril,
            "prev_progreso": round(prev["progreso"], 4) if prev_ok else round(progreso, 4),
            "prev_crossing_progreso": (
                round(prev["crossing_progreso"], 4)
                if prev and prev.get("crossing_progreso") is not None
                else 0.0
            ),
            "tiempo_viaje": v.tiempo_viaje,
            "tiempo_estimado_cruce_s": est.get("tiempo_estimado_cruce_s"),
            "demora_semaforo_s": est.get("demora_semaforo_s"),
        })

    # KPIs compactos para comparación
    dt_h = max(float(sim.t) / 3600.0, 1.0 / 3600.0)
    accesos_activos = [
        t for t, tasa in sim.entradas.items()
        if tasa > 0 and t in met["por_calle"]
    ]
    ocup_max_acceso = 0.0
    calle_peor_cola = "-"
    for t in accesos_activos:
        c = met["por_calle"][t]
        pct = min(100.0, (float(c["cola_max_m"]) / max(float(c["largo_m"]), 1.0)) * 100.0)
        if pct >= ocup_max_acceso:
            ocup_max_acceso = pct
            calle_peor_cola = t

    nodos_vecinos = ond.get("nodos_adyacentes", [])
    peor_vecino = max(nodos_vecinos, key=lambda n: n["congestion"], default=None)
    max_cong_vecino_pct = round(peor_vecino["congestion"] * 100.0, 1) if peor_vecino else 0.0

    kpis_resumen = {
        "throughput_veh_h": round(met["completados"] / dt_h, 1) if sim.t > 0 else 0.0,
        "demora_prom_veh_s": round(float(met["demora_prom_s_por_vehiculo"]), 1),
        "demora_prom_persona_s": round(float(met["demora_prom_s_por_persona"]), 1),
        "los_global": met["los_global"],
        "vel_media_viaje_kmh": _vel_media_viaje_od(met),
        "ocupacion_max_acceso_pct": round(ocup_max_acceso, 1),
        "calle_peor_cola": calle_peor_cola,
        "congestion_max_vecino_pct": max_cong_vecino_pct,
        "nodo_vecino_critico": peor_vecino["id"] if peor_vecino else "-",
        "generados": int(met["generados"]),
        "completados": int(met["completados"]),
        "pendientes_en_red": int(met["pendientes_en_red"]),
        "rechazados_total": int(sum(c["rechazados"] for c in met["por_calle"].values())),
    }

    return {
        "etiqueta": etiqueta,
        "t": sim.t,
        "entropia": round(sim.entropia, 3),
        "margen_seguridad": round(sim.margen, 2),
        "vehiculos": vehiculos,
        "semaforos": _estado_semaforos_sim(sim),
        "metricas": met,
        "kpis": kpis_resumen,
        "historial": historial,
        "entradas_actuales": dict(sim.entradas),
        "ocupacion_maxima": dict(sim.ocupacion_maxima),
        "rutas_actuales": {k: dict(v) for k, v in sim.rutas.items()},
        "tramos_estado": tramos_estado,
        "probabilidad_tipo": dict(sim.probabilidad_tipo),
        "calibracion_geh": _calcular_geh_sim(met, aforos_reales),
        "ondas": ond,
    }


def _construir_comparacion_dual(snap_real: dict, snap_sim: dict) -> dict:
    """Calcula tabla de indicadores A0 Realidad vs. Simulado con deltas y veredicto anti-traslado."""
    k0 = snap_real["kpis"]
    k1 = snap_sim["kpis"]

    def fila_kpi(key: str, nombre: str, unidad: str, direccion: str, extra0: str = "", extra1: str = "") -> dict:
        v0 = float(k0.get(key, 0.0))
        v1 = float(k1.get(key, 0.0))
        diff = round(v1 - v0, 1)
        pct = round(((v1 - v0) / v0) * 100.0, 1) if abs(v0) > 1e-6 else 0.0
        if abs(diff) < 0.05:
            estado = "neutro"
        elif direccion == "mayor":
            estado = "mejora" if diff > 0 else "empeora"
        else:
            estado = "mejora" if diff < 0 else "empeora"
        return {
            "id": key,
            "nombre": nombre,
            "unidad": unidad,
            "direccion": direccion,
            "real": round(v0, 1),
            "simulado": round(v1, 1),
            "extra_real": extra0,
            "extra_simulado": extra1,
            "delta": diff,
            "delta_pct": pct,
            "estado": estado,
        }

    indicadores = [
        fila_kpi("throughput_veh_h", "Flujo Descargado (Throughput)", "veh/h", "mayor"),
        fila_kpi("demora_prom_veh_s", "Demora Promedio Vehicular", "s/veh", "menor", f"LOS {k0['los_global']}", f"LOS {k1['los_global']}"),
        fila_kpi("demora_prom_persona_s", "Demora Promedio por Persona", "s/pers", "menor"),
        fila_kpi("vel_media_viaje_kmh", "Velocidad Media de Viaje (O-D)", "km/h", "mayor"),
        fila_kpi("ocupacion_max_acceso_pct", "Ocupación Máx. de Cola", "% cuadra", "menor", k0["calle_peor_cola"], k1["calle_peor_cola"]),
        fila_kpi("congestion_max_vecino_pct", "Congestión Máx. Nodo Vecino (Ondas)", "% sat.", "menor", k0["nodo_vecino_critico"], k1["nodo_vecino_critico"]),
    ]

    # Comparación por calle
    por_calle_comp = []
    calles_real = snap_real["metricas"]["por_calle"]
    calles_sim = snap_sim["metricas"]["por_calle"]
    alertas_traslado: list[str] = []

    for tramo_id, c0 in calles_real.items():
        c1 = calles_sim.get(tramo_id)
        if not c1:
            por_calle_comp.append({
                "tramo": tramo_id,
                "cortada": True,
                "cola_real_m": c0["cola_actual_m"],
                "cola_sim_m": 0.0,
                "ocup_real_pct": round(min(100.0, (c0["cola_max_m"] / max(c0["largo_m"], 1.0)) * 100.0), 1),
                "ocup_sim_pct": 0.0,
                "flujo_real_h": c0["flujo_sim_veh_h"],
                "flujo_sim_h": 0.0,
                "vel_real_kmh": c0["velocidad_prom_kmh"],
                "vel_sim_kmh": 0.0,
            })
            continue
        largo = max(float(c0["largo_m"]), 1.0)
        ocup0 = round(min(100.0, (float(c0["cola_max_m"]) / largo) * 100.0), 1)
        ocup1 = round(min(100.0, (float(c1["cola_max_m"]) / largo) * 100.0), 1)
        if ocup1 >= 70.0 and ocup1 > ocup0 + 5.0:
            alertas_traslado.append(f"Spillback crítico en {tramo_id} ({ocup0:.0f}% → {ocup1:.0f}%)")
        por_calle_comp.append({
            "tramo": tramo_id,
            "cortada": False,
            "cola_real_m": c0["cola_actual_m"],
            "cola_sim_m": c1["cola_actual_m"],
            "cola_max_real_m": c0["cola_max_m"],
            "cola_max_sim_m": c1["cola_max_m"],
            "ocup_real_pct": ocup0,
            "ocup_sim_pct": ocup1,
            "flujo_real_h": c0["flujo_sim_veh_h"],
            "flujo_sim_h": c1["flujo_sim_veh_h"],
            "vel_real_kmh": c0["velocidad_prom_kmh"],
            "vel_sim_kmh": c1["velocidad_prom_kmh"],
        })

    # Comparación de nodos adyacentes (ondas.py)
    vecinos_real = {n["id"]: n for n in snap_real["ondas"].get("nodos_adyacentes", [])}
    vecinos_sim = {n["id"]: n for n in snap_sim["ondas"].get("nodos_adyacentes", [])}
    vecinos_comp = []
    for nid, n0 in vecinos_real.items():
        n1 = vecinos_sim.get(nid)
        if not n1:
            continue
        c0_pct = round(n0["congestion"] * 100.0, 1)
        c1_pct = round(n1["congestion"] * 100.0, 1)
        diff_pp = round(c1_pct - c0_pct, 1)
        if diff_pp > 10.0:
            alertas_traslado.append(f"Taco desplazado al nodo vecino {nid} ({c0_pct:.1f}% → {c1_pct:.1f}%, +{diff_pp:.1f} pp)")
        vecinos_comp.append({
            "nodo": nid,
            "flujo_real_vh": n0["flujo_entrante_vh"],
            "flujo_sim_vh": n1["flujo_entrante_vh"],
            "cong_real_pct": c0_pct,
            "cong_sim_pct": c1_pct,
            "delta_cong_pp": diff_pp,
            "los_real": n0["los"],
            "los_sim": n1["los"],
            "ola_verde_real_s": n0["offset_ola_verde_s"],
            "ola_verde_sim_s": n1["offset_ola_verde_s"],
        })

    # Veredicto automático anti-traslado
    dem_diff = k1["demora_prom_veh_s"] - k0["demora_prom_veh_s"]
    rech_diff = k1["rechazados_total"] - k0["rechazados_total"]
    if alertas_traslado:
        veredicto = {
            "codigo": "TACO_TRASLADADO",
            "titulo": "Taco Trasladado (Veto Anti-Spillback)",
            "detalle": " · ".join(alertas_traslado[:2]),
            "nivel": "danger",
        }
    elif dem_diff <= -0.2 and k1["throughput_veh_h"] >= k0["throughput_veh_h"] * 0.98 and rech_diff <= 2:
        veredicto = {
            "codigo": "MEJORA_SIN_TRASLADO",
            "titulo": "Mejora Global Sin Trasladar el Taco",
            "detalle": f"Demora baja {abs(dem_diff):.1f}s sin saturar calles ni nodos vecinos.",
            "nivel": "ok",
        }
    elif dem_diff >= 0.4 or rech_diff >= 5:
        veredicto = {
            "codigo": "DEGRADACION_RED",
            "titulo": "Degradación Operacional de Red",
            "detalle": f"Aumenta demora ({dem_diff:+.1f}s) o rechazos en entrada ({rech_diff:+d} veh).",
            "nivel": "warn",
        }
    else:
        veredicto = {
            "codigo": "NEUTRO",
            "titulo": "Impacto Neutro / En Estabilización",
            "detalle": "Avanza +120s o aplica un cambio mayor para observar convergencia plena.",
            "nivel": "neutral",
        }

    return {
        "demanda_identica_crn": (k0["generados"] + k0["rechazados_total"]) == (k1["generados"] + k1["rechazados_total"]),
        "veredicto": veredicto,
        "alertas_traslado": alertas_traslado,
        "indicadores": indicadores,
        "por_calle": por_calle_comp,
        "vecinos_ondas": vecinos_comp,
    }


class ControladorDual:
    """Motor dual sincronizado en lockstep: A0 Realidad Calibrada vs. Escenario Simulado."""

    def __init__(self, config: dict, seed: int = 42):
        self.base_config = copy.deepcopy(config)
        self.lock = threading.Lock()
        self.seed = int(seed)
        raw_aforos = config.get("aforos_reales")
        self.aforos_reales: dict[str, float] = (
            {str(k): float(v) for k, v in raw_aforos.items()}
            if isinstance(raw_aforos, dict)
            else {}
        )
        self.contrato_a0 = _read_json_if_exists(CONTRATO_A0_PATH) or {}
        self.datos_reales_cv = _read_json_if_exists(DATA_FINAL_OBS_PATH) or {}
        self.comparacion_monitor = _read_json_if_exists(MONITOR_COMP_PATH) or {}
        self._inicializar(seed=self.seed, mantener_dual=False)

    def _inicializar(self, seed: int, mantener_dual: bool = False):
        self.seed = int(seed)
        self.sim_real = Simulador(copy.deepcopy(self.base_config), seed=self.seed)
        self.prev_real: dict[int, dict] = {}
        self.hist_real: list[dict] = []
        self._registrar_hist(self.sim_real, self.hist_real)

        if mantener_dual and getattr(self, "cambios_activos", None):
            self.dual_activo = True
            self.t_inicio_dual = 0
            self.sim_prop = copy.deepcopy(self.sim_real)
            self.prev_prop: dict[int, dict] = {}
            self.hist_prop: list[dict] = copy.deepcopy(self.hist_real)
            for item in self.cambios_activos:
                self.sim_prop.aplicar_cambios(copy.deepcopy(item["payload"]))
        else:
            self.dual_activo = False
            self.t_inicio_dual = None
            self.sim_prop: Simulador | None = None
            self.prev_prop = {}
            self.hist_prop = []
            self.propuesta_activa_id: str | None = None
            self.cambios_activos: list[dict] = []

    def _registrar_hist(self, sim: Simulador, hist: list[dict]):
        met = sim.metricas()
        cola_total = sum(
            sim.cola_metros(t)
            for t, spec in sim.tramos.items()
            if spec.get("hasta") in sim.semaforos
        )
        hist.append({
            "t": sim.t,
            "completados": met["completados"],
            "en_red": met["pendientes_en_red"],
            "demora": met["demora_prom_s_por_vehiculo"],
            "cola_total": round(cola_total, 1),
        })
        if len(hist) > 180:
            del hist[:-180]

    def _activar_dual_unlocked(self):
        if not self.dual_activo or self.sim_prop is None:
            self.dual_activo = True
            self.t_inicio_dual = self.sim_real.t
            self.sim_prop = copy.deepcopy(self.sim_real)
            self.prev_prop = copy.deepcopy(self.prev_real)
            self.hist_prop = copy.deepcopy(self.hist_real)

    def step(self, pasos: int = 1) -> dict:
        pasos = max(1, min(int(pasos), 180))
        with self.lock:
            for i in range(pasos):
                if i == pasos - 1:
                    self.prev_real = _capturar_previos_sim(self.sim_real)
                    if self.dual_activo and self.sim_prop is not None:
                        self.prev_prop = _capturar_previos_sim(self.sim_prop)
                self.sim_real.paso()
                self._registrar_hist(self.sim_real, self.hist_real)
                if self.dual_activo and self.sim_prop is not None:
                    self.sim_prop.paso()
                    self._registrar_hist(self.sim_prop, self.hist_prop)
            return self._estado_unlocked()

    def aplicar_cambios(self, cambios: dict, descripcion: str = "") -> dict:
        with self.lock:
            self._activar_dual_unlocked()
            assert self.sim_prop is not None
            self.sim_prop.aplicar_cambios(copy.deepcopy(cambios))
            etiqueta = descripcion or self._describir_cambios(cambios)
            self.cambios_activos.append({"etiqueta": etiqueta, "payload": copy.deepcopy(cambios)})
            if len(self.cambios_activos) > 12:
                self.cambios_activos = self.cambios_activos[-12:]
            return self._estado_unlocked()

    def aplicar_propuesta(self, propuesta_id: str, desde_t0: bool = False) -> dict:
        if propuesta_id not in PROPUESTAS_DEMO:
            raise ValueError(f"Propuesta desconocida: {propuesta_id}")
        spec = PROPUESTAS_DEMO[propuesta_id]
        with self.lock:
            self.propuesta_activa_id = propuesta_id
            self.cambios_activos = [{"etiqueta": spec["nombre"], "payload": copy.deepcopy(spec["cambios"])}]
            if desde_t0:
                self._inicializar(seed=self.seed, mantener_dual=True)
            else:
                # Clona limpio desde la realidad actual para que no se acumulen presets viejos
                self.dual_activo = True
                self.t_inicio_dual = self.sim_real.t
                self.sim_prop = copy.deepcopy(self.sim_real)
                self.prev_prop = copy.deepcopy(self.prev_real)
                self.hist_prop = copy.deepcopy(self.hist_real)
                self.sim_prop.aplicar_cambios(copy.deepcopy(spec["cambios"]))
            return self._estado_unlocked()

    def salir_dual(self) -> dict:
        with self.lock:
            self.dual_activo = False
            self.t_inicio_dual = None
            self.sim_prop = None
            self.prev_prop = {}
            self.hist_prop = []
            self.propuesta_activa_id = None
            self.cambios_activos = []
            return self._estado_unlocked()

    def reset(self, seed: int | None = None, mantener_dual: bool = False) -> dict:
        with self.lock:
            nueva_seed = self.seed if seed is None else int(seed)
            self._inicializar(seed=nueva_seed, mantener_dual=bool(mantener_dual))
            return self._estado_unlocked()

    def estado(self) -> dict:
        with self.lock:
            return self._estado_unlocked()

    def config_publica(self) -> dict:
        with self.lock:
            cfg = copy.deepcopy(self.base_config)
            cfg["propuestas_demo"] = {
                k: {"nombre": v["nombre"], "tag": v["tag"], "descripcion": v["descripcion"]}
                for k, v in PROPUESTAS_DEMO.items()
            }
            return cfg

    def datos_evidencia_real(self) -> dict:
        with self.lock:
            return {
                "contrato_a0": self.contrato_a0,
                "flujos_observados_cv": self.datos_reales_cv,
                "monitor_comparable_v3": self.comparacion_monitor,
                "aforos_reales": self.aforos_reales,
            }

    def exportar_csv(self) -> str:
        with self.lock:
            st = self._estado_unlocked()
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(["t_s", "seed", "dual_activo", "indicador", "unidad", "a0_realidad", "escenario_simulado", "delta", "delta_pct", "estado"])
            if st["comparacion"]:
                for ind in st["comparacion"]["indicadores"]:
                    writer.writerow([
                        st["t"], st["seed"], True, ind["nombre"], ind["unidad"],
                        ind["real"], ind["simulado"], ind["delta"], ind["delta_pct"], ind["estado"],
                    ])
            else:
                k0 = st["realidad"]["kpis"]
                for k, v in k0.items():
                    writer.writerow([st["t"], st["seed"], False, k, "", v, "", "", "", "solo_a0"])
            return buf.getvalue()

    @staticmethod
    def _describir_cambios(cambios: dict) -> str:
        partes = []
        if "semaforos" in cambios:
            for nodo, s in cambios["semaforos"].items():
                partes.append(f"Semáforo {nodo} (ciclo {s.get('ciclo', '?')}s)")
        if "semaforos_desfase" in cambios:
            partes.append("Desfase semafórico")
        if "carriles" in cambios:
            for tr, sp in cambios["carriles"].items():
                act = sp.get("activos") if isinstance(sp, dict) else sp
                partes.append(f"{tr}: {act} carriles")
        if "rutas" in cambios:
            partes.append("Virajes: " + ", ".join(cambios["rutas"].keys()))
        if "tramos_ocultos" in cambios:
            partes.append("Corte: " + ", ".join(cambios["tramos_ocultos"]))
        if "ocupacion_maxima" in cambios:
            partes.append("Capacidad: " + ", ".join(cambios["ocupacion_maxima"].keys()))
        if "entradas" in cambios:
            partes.append("Flujos: " + ", ".join(cambios["entradas"].keys()))
        if "entropia" in cambios:
            partes.append(f"Entropía {cambios['entropia']}")
        return " · ".join(partes) if partes else "Cambio vial"

    def _estado_unlocked(self) -> dict:
        snap_real = _snapshot_sim(
            self.sim_real,
            self.prev_real,
            self.hist_real,
            self.aforos_reales,
            etiqueta="A0 — Realidad Calibrada (MUT 13:00–18:00)",
        )
        snap_sim = None
        comp = None
        if self.dual_activo and self.sim_prop is not None:
            titulo_sim = (
                PROPUESTAS_DEMO[self.propuesta_activa_id]["nombre"]
                if self.propuesta_activa_id in PROPUESTAS_DEMO
                else "Escenario Simulado (Intervenido)"
            )
            snap_sim = _snapshot_sim(
                self.sim_prop,
                self.prev_prop,
                self.hist_prop,
                self.aforos_reales,
                etiqueta=titulo_sim,
            )
            comp = _construir_comparacion_dual(snap_real, snap_sim)

        return {
            "dual_activo": self.dual_activo,
            "t": self.sim_real.t,
            "t_inicio_dual": self.t_inicio_dual,
            "seed": self.seed,
            "propuesta_activa_id": self.propuesta_activa_id,
            "cambios_activos": [c["etiqueta"] for c in self.cambios_activos],
            "realidad": snap_real,
            "simulado": snap_sim,
            "comparacion": comp,
        }


class GestorSesiones:
    """Mantiene una instancia independiente de `ControladorDual` por navegador (`X-Session-Id`),
    para que varios integrantes del grupo o jurados puedan usar la URL pública sin pisarse."""

    def __init__(self, config: dict, seed: int = 42, max_sesiones: int = 24):
        self.base_config = copy.deepcopy(config)
        self.seed = int(seed)
        self.max_sesiones = max_sesiones
        self.lock = threading.Lock()
        self.sesiones: OrderedDict[str, ControladorDual] = OrderedDict()

    def obtener(self, sid: str | None) -> ControladorDual:
        clave = (sid or "default").strip()[:64] or "default"
        with self.lock:
            ctrl = self.sesiones.get(clave)
            if ctrl is not None:
                self.sesiones.move_to_end(clave)
                return ctrl
            ctrl = ControladorDual(config=self.base_config, seed=self.seed)
            self.sesiones[clave] = ctrl
            while len(self.sesiones) > self.max_sesiones:
                self.sesiones.popitem(last=False)
            return ctrl


def crear_handler(gestor: GestorSesiones | ControladorDual):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _ctrl(self) -> ControladorDual:
            if isinstance(gestor, ControladorDual):
                return gestor
            sid = self.headers.get("X-Session-Id")
            return gestor.obtener(sid)

        def log_message(self, format, *args):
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

        def _send_csv(self, csv_text: str, filename: str = "comparacion_a0_vs_simulado.csv"):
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
            return json.loads(raw.decode("utf-8")) if raw else {}

        def do_GET(self):
            parsed = urlparse(self.path)
            path = unquote(parsed.path)

            if path in ("/", "/index.html"):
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
                self._send_json(ctrl.estado())
                return

            if path in ("/api/escenario/real", "/api/calibracion"):
                self._send_json(ctrl.datos_evidencia_real())
                return

            if path == "/api/escenario/simulado":
                st = ctrl.estado()
                self._send_json({
                    "dual_activo": st["dual_activo"],
                    "t": st["t"],
                    "simulado": st["simulado"],
                    "comparacion": st["comparacion"],
                })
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
                    self._send_json(ctrl.step(pasos=body.get("pasos", 1)))
                    return
                if path == "/api/cambios":
                    desc = body.pop("_descripcion", "") if isinstance(body, dict) else ""
                    self._send_json(ctrl.aplicar_cambios(body, descripcion=desc))
                    return
                if path == "/api/propuesta":
                    self._send_json(
                        ctrl.aplicar_propuesta(
                            propuesta_id=str(body.get("id", "")),
                            desde_t0=bool(body.get("desde_t0", False)),
                        )
                    )
                    return
                if path == "/api/reset":
                    self._send_json(
                        ctrl.reset(
                            seed=body.get("seed"),
                            mantener_dual=bool(body.get("mantener_dual", False)),
                        )
                    )
                    return
                if path == "/api/salir_dual":
                    self._send_json(ctrl.salir_dual())
                    return
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=400)
                return

            self.send_error(HTTPStatus.NOT_FOUND, "Endpoint no encontrado")

    return Handler


def main(argv=None) -> int:
    env_port = os.environ.get("PORT")
    default_port = int(env_port) if env_port else 8000
    default_host = os.environ.get("HOST", "0.0.0.0" if env_port else "127.0.0.1")

    ap = argparse.ArgumentParser(description="Gemelo Digital Urbano — App Dual A0 vs. Simulado")
    ap.add_argument("--host", default=default_host, help=f"Host HTTP (default: {default_host})")
    ap.add_argument("--port", type=int, default=default_port, help=f"Puerto HTTP (default: {default_port})")
    ap.add_argument(
        "--escenario",
        default=str(A0_ESCENARIO_PATH if A0_ESCENARIO_PATH.exists() else FALLBACK_ESCENARIO_PATH),
        help="Ruta al escenario base A0 JSON",
    )
    ap.add_argument("--seed", type=int, default=42, help="Semilla CRN (default: 42)")
    ap.add_argument("--no-browser", action="store_true", help="No abrir navegador automáticamente")
    args = ap.parse_args(argv)

    with open(args.escenario, encoding="utf-8") as fh:
        config = json.load(fh)

    gestor = GestorSesiones(config=config, seed=args.seed)
    server = ThreadingHTTPServer((args.host, args.port), crear_handler(gestor))
    url = f"http://{args.host}:{args.port}"
    print(f"Gemelo Digital Urbano (MVP Dual A0 vs. Simulado) corriendo en {url}", flush=True)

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
    raise SystemExit(main())
