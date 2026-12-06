#!/usr/bin/env python3
"""Monitor Comparable v3 Multi-Acceso (Rutas Simuladas vs. Datos Reales CV — MUT).

Observa cualquier corrida de `simulador_particulas.Simulador` (incluyendo rutas reales
de intersección `cruce_{entrada}_{salida}`, multi-carril, fases verde/amarillo/rojo,
presets o intervenciones en caliente `--cambios`) y calcula **exactamente las mismas
métricas que `cv_pipeline/` (Fases 1 a 7)** en ventanas discretas de 60 segundos para
compararlas 1-a-1 con los datos reales de `data_final/`.

Salidas generadas en `--salida-dir` (default: `resultados/`):
  1. `analisis_simulado_mut.csv`          (esquema idéntico a `data_final/analisis_trafico_mut.csv`)
  2. `analisis_simulado_mut.xlsx`         (4 hojas idénticas a Fase 7 v3)
  3. `flujos_simulados_mut.json`          (esquema idéntico a `data_final/flujos_mut_observados.json`)
  4. `comparacion_real_vs_simulado.csv`   (tabla lado a lado Real vs. Simulado + GEH + Error %)
  5. `comparacion_real_vs_simulado.xlsx`  (4 hojas ejecutivas: Accesos+GEH, Global, Salidas+OD, Bloques)
  6. `comparacion_real_vs_simulado.json`  (resumen estructurado para dashboards, Optuna o Vellum)

Ejemplos de uso:
  # 1) Correr escenario base y comparar automáticamente con `data_final/`:
  python monitor_comparable.py

  # 2) Correr con el perfil horario real de los 30 clips + composición real observada:
  python monitor_comparable.py --perfil-real

  # 3) Probar un preset o una intervención de rutas/semáforos y comparar contra real:
  python monitor_comparable.py --preset hora_punta
  python monitor_comparable.py --escenario escenario_tobalaba.json --cambios mi_cambio.json

  # 4) Solo regenerar la comparación cuando ya existan los archivos:
  python monitor_comparable.py --solo-comparar
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import copy
import csv
import json
import math
from pathlib import Path
import sys
from typing import Any

import numpy as np
from openpyxl import Workbook  # type: ignore[import-not-found]
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side  # type: ignore[import-not-found]
from openpyxl.utils import get_column_letter  # type: ignore[import-not-found]

from cv_pipeline.phase7_export_report import (
    PEAK_BLOCK_SUMMARY_HEX,
    _build_columns_schema,
    build_observed_flows_json,
    compute_block_statistics,
    export_csv,
    export_excel,
)
from cv_pipeline.utils import (
    GEOMETRY_CONFIG_PATH,
    MANIFEST_PATH,
    PROJECT_ROOT,
    RESULTS_DIR,
    atomic_write_json,
    ensure_pipeline_dirs,
    iter_approaches,
    iter_exits,
    load_manifest,
    parse_horario_to_block,
    read_json,
)
from simulador_particulas import Simulador

DEFAULT_SCENARIO_PATH: Path = PROJECT_ROOT / "escenario_a0_realidad.json"
DATA_FINAL_DIR: Path = PROJECT_ROOT / "data_final"

# Mapeo canónico entre los ejes reales de la cámara MUT (config_geometria.json v3)
# y los tramos del simulador (`escenario_tobalaba.json`).
APPROACH_SIM_MAP: dict[str, str] = {
    "apoquindo_in": "Apoquindo_in",
    "tobalaba_in": "Tobalaba_S_in",
    "nueva_providencia_in": "Providencia_in",
}

EXIT_SIM_MAP: dict[str, str] = {
    "encomenderos_out": "Encomenderos_out",
    "tajamar_out": "Vitacura_out",
    "nueva_providencia_out": "Providencia_out",
    "apoquindo_out": "Apoquindo_out",
    "tobalaba_sur_out": "Tobalaba_S_out",
}

COMPARISON_GLOBAL_METRICS: list[tuple[str, str, str]] = [
    ("vehiculos_totales", "Vehículos Activos/Vistos (unid/min)", "Accesos observados en ventana 60 s"),
    ("autos", "Autos (unid/min)", "Desglose por tipo vehicular"),
    ("buses", "Buses (unid/min)", "Desglose por tipo vehicular"),
    ("camiones", "Camiones (unid/min)", "Desglose por tipo vehicular"),
    ("motos", "Motos (unid/min)", "Desglose por tipo vehicular"),
    ("apoquindo_in_flujo_h", "Apoquindo In — Flujo (veh/h)", "Entrada Oriente (3 pistas)"),
    ("apoquindo_in_demanda_h", "Apoquindo In — Demanda (veh/h)", "Descargados + retenidos en cola"),
    ("tobalaba_in_flujo_h", "Tobalaba In — Flujo (veh/h)", "Entrada Sur->Norte (2 pistas Norte)"),
    ("tobalaba_in_demanda_h", "Tobalaba In — Demanda (veh/h)", "Descargados + retenidos en cola"),
    ("nueva_providencia_in_flujo_h", "N. Providencia In — Flujo (veh/h)", "Entrada SO->NE (3 pistas)"),
    ("nueva_providencia_in_demanda_h", "N. Providencia In — Demanda (veh/h)", "Descargados + retenidos en cola"),
    ("luz_verde_seg", "Luz Verde Prom. (s/min)", "Promedio entre los 3 accesos"),
    ("luz_amarilla_seg", "Luz Amarilla Prom. (s/min)", "Transición verde->rojo"),
    ("luz_roja_seg", "Luz Roja + Todo-Rojo Prom. (s/min)", "Promedio entre los 3 accesos"),
    ("vehiculos_llegan_en_verde", "Llegadas en Verde (veh/min)", "Total 3 accesos"),
    ("tiempo_detencion_promedio_seg", "Detención Prom. en Rojo (s)", "Solo vel < 0.5 m/s en rojo/amarillo (>=1 s)"),
    ("flujo_veh_min", "Flujo Total Descarga (veh/min)", "Suma de los 3 accesos mapeados"),
    ("flujo_veh_hora", "Flujo Total Descarga (veh/h)", "Suma horaria de los 3 accesos mapeados"),
    ("demanda_veh_min", "Demanda Total (veh/min)", "Descarga + retenidos fin de ventana"),
    ("demanda_veh_hora", "Demanda Total (veh/h)", "Demanda horaria total"),
    ("flujo_saturacion_veh_h_verde", "Flujo Saturación HCM (veh/h verde)", "Suma de flujos saturados por acceso"),
    ("tiempo_verde_efectivo_seg", "Verde Efectivo HCM Prom. (s/min)", "G - 2.0s arranque - 1.5s despeje"),
]


def configure_console_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass


def calcular_geh(sim_m: float | None, real_c: float | None) -> tuple[float | None, str]:
    """Calcula el estadístico GEH estándar de ingeniería de transporte."""
    if sim_m is None or real_c is None:
        return None, "SIN_DATO"
    denom = float(sim_m) + float(real_c)
    if denom <= 1e-9:
        return 0.0, "CALIBRADO"
    geh = math.sqrt(2.0 * ((float(sim_m) - float(real_c)) ** 2) / denom)
    geh_r = round(geh, 2)
    if geh_r < 5.0:
        return geh_r, "CALIBRADO"
    if geh_r < 10.0:
        return geh_r, "ACEPTABLE"
    return geh_r, "DESCALIBRADO"


def resolve_real_paths(real_dir: Path | None = None) -> tuple[Path, Path]:
    """Localiza `analisis_trafico_mut.csv` y `flujos_mut_observados.json` priorizando `data_final/`."""
    candidates = [real_dir] if real_dir is not None else [DATA_FINAL_DIR, RESULTS_DIR]
    for base in candidates:
        if base is None:
            continue
        csv_p = base / "analisis_trafico_mut.csv"
        json_p = base / "flujos_mut_observados.json"
        if csv_p.exists() or json_p.exists():
            return csv_p, json_p
    return DATA_FINAL_DIR / "analisis_trafico_mut.csv", DATA_FINAL_DIR / "flujos_mut_observados.json"


# =============================================================================
# OBSERVADOR MULTI-ACCESO + MULTI-CARRIL + MATRIZ O–D SOBRE `Simulador`
# =============================================================================

class MonitorMultiAccesoSimulado:
    """Observa `Simulador` tick a tick produciendo exactamente las métricas de Fases 1..6 v3
    para todos los accesos mapeados, sus carriles físicos (`v.carril`), las 5 salidas y la
    matriz de virajes Origen → Destino.
    """

    def __init__(
        self,
        sim: Simulador,
        geometry: dict[str, Any],
        approach_map: dict[str, str] | None = None,
        exit_map: dict[str, str] | None = None,
    ) -> None:
        self.sim = sim
        self.geometry = geometry
        self.approaches = iter_approaches(geometry)
        self.exits = iter_exits(geometry)

        # Resolver mapeo acceso_cv -> tramo_simulador
        self.acc_to_sim: dict[str, str] = {}
        self.sim_to_acc: dict[str, str] = {}
        custom_acc = approach_map or {}
        for acc in self.approaches:
            aid = str(acc["id"])
            sim_t = custom_acc.get(aid) or acc.get("simulador_tramo") or APPROACH_SIM_MAP.get(aid)
            if sim_t and sim_t in sim.tramos:
                self.acc_to_sim[aid] = str(sim_t)
                self.sim_to_acc[str(sim_t)] = aid

        # Resolver mapeo salida_cv -> tramo_simulador
        self.exit_to_sim: dict[str, str] = {}
        self.sim_to_exit: dict[str, str] = {}
        custom_ex = exit_map or {}
        for ex in self.exits:
            eid = str(ex["id"])
            sim_t = custom_ex.get(eid) or EXIT_SIM_MAP.get(eid) or ex.get("simulador_tramo")
            if sim_t and sim_t in sim.tramos:
                self.exit_to_sim[eid] = str(sim_t)
                self.sim_to_exit[str(sim_t)] = eid

        p = geometry.get("parametros_ingenieria") or {}
        self.v_stop_ms: float = 0.5
        self.zona_cola_m: float = 55.0  # Equivale al campo visual de zona_cola de la cámara MUT
        self.n_discard_startup: int = int(p.get("vehiculos_descartados_arranque", 2))
        self.l1_startup_s: float = float(p.get("perdida_arranque_seg", 2.0))
        self.l2_clearance_s: float = float(p.get("perdida_despeje_seg", 1.5))
        self.h_min_s: float = float(p.get("headway_saturacion_min_seg", 0.65))
        self.h_max_s: float = float(p.get("headway_saturacion_max_seg", 4.5))

        self._last_t: float | None = None
        # vid -> (tramo, carril, pos, vel, tipo, ruta, crossing_active, origen_tramo)
        self._prev_veh: dict[int, tuple[str, int, float, float, str, str, bool, str]] = {}
        self.reiniciar_ventana()

    def _resolver_salida_real(self, tramo_o_ruta: str) -> str | None:
        """Convierte un tramo `*_out` o un tramo-ruta `cruce_{in}_{out}` al `exit_id` real."""
        if not tramo_o_ruta:
            return None
        if tramo_o_ruta in self.sim_to_exit:
            return self.sim_to_exit[tramo_o_ruta]
        spec = self.sim.tramos.get(tramo_o_ruta) or {}
        if spec.get("ruta_hacia") in self.sim_to_exit:
            return self.sim_to_exit[str(spec["ruta_hacia"])]
        if spec.get("hasta") in self.sim_to_exit:
            return self.sim_to_exit[str(spec["hasta"])]
        return None

    def reiniciar_ventana(self) -> None:
        self.win_steps: int = 0
        self.win_duration_s: float = 0.0

        # Por acceso_id
        self.win_seen_veh: dict[str, dict[int, str]] = {a["id"]: {} for a in self.approaches}
        self.win_lane_veh: dict[str, dict[int, set[int]]] = {
            a["id"]: defaultdict(set) for a in self.approaches
        }
        self.win_signal_states: dict[str, list[str]] = {a["id"]: [] for a in self.approaches}
        self.win_arrived_ids: dict[str, set[int]] = {a["id"]: set() for a in self.approaches}
        self.win_arrivals_green: dict[str, int] = {a["id"]: 0 for a in self.approaches}
        self.win_red_stopped_s: dict[str, dict[int, float]] = {
            a["id"]: defaultdict(float) for a in self.approaches
        }
        self.win_crossed_ids: dict[str, set[int]] = {a["id"]: set() for a in self.approaches}
        # (t_rel_s, vid, carril, estado_luz)
        self.win_crossings: dict[str, list[tuple[float, int, int, str]]] = {
            a["id"]: [] for a in self.approaches
        }
        self.win_queue_start: dict[str, list[int]] = {a["id"]: [] for a in self.approaches}
        self.win_retained_end: dict[str, set[int]] = {a["id"]: set() for a in self.approaches}

        # Salidas y matriz O–D
        self.win_exit_ids: dict[str, set[int]] = {e["id"]: set() for e in self.exits}
        self.win_od_counts: dict[str, dict[str, int]] = {
            a["id"]: {e["id"]: 0 for e in self.exits} for a in self.approaches
        }
        self.win_all_seen_veh: dict[int, str] = {}

        # Registrar vehículos ya presentes al inicio de la ventana en los accesos monitoreados
        for v in self.sim.vehiculos:
            aid = self.sim_to_acc.get(v.tramo)
            if aid is not None and v.crossing is None:
                self.win_seen_veh[aid][v.id] = v.tipo
                self.win_lane_veh[aid][int(v.carril)].add(v.id)
                self.win_all_seen_veh[v.id] = v.tipo

    def sincronizar_estado_inicial(self) -> None:
        self._last_t = float(self.sim.t)
        self._prev_veh = {
            v.id: (
                v.tramo,
                int(v.carril),
                float(v.pos),
                float(v.vel),
                str(v.tipo),
                str(v.ruta),
                v.crossing is not None,
                str(v.origen_tramo),
            )
            for v in self.sim.vehiculos
        }
        self.reiniciar_ventana()

    def registrar_paso(self) -> None:
        """Llamar exactamente una vez después de cada `sim.paso()`."""
        sim = self.sim
        cur_t = float(sim.t)
        if self._last_t is not None and abs(cur_t - self._last_t) < 1e-9:
            return

        dt = float(getattr(sim, "dt", 1))
        t_eval = max(0.0, cur_t - dt)

        self.win_steps += 1
        t_rel = self.win_steps * dt
        self.win_duration_s = t_rel

        # 1) Estado exacto de semáforo por cada acceso monitoreado
        estado_acc: dict[str, str] = {}
        for aid, sim_t in self.acc_to_sim.items():
            spec = sim.tramos.get(sim_t)
            sem = sim.semaforos.get(spec.get("hasta")) if spec else None
            est = sem.estado(t_eval, sim_t) if sem else "verde"
            estado_acc[aid] = est
            self.win_signal_states[aid].append(est)

            stopped_prev = sum(
                1
                for (pt, _pc, _pp, pv, _ptp, _pr, pcr, _po) in self._prev_veh.values()
                if pt == sim_t and (not pcr) and pv < self.v_stop_ms
            )
            self.win_queue_start[aid].append(stopped_prev)

        # 2) Inspeccionar vehículos actuales
        curr_veh: dict[int, tuple[str, int, float, float, str, str, bool, str]] = {}
        in_acc_now: dict[str, set[int]] = {a["id"]: set() for a in self.approaches}

        for v in sim.vehiculos:
            in_cross = v.crossing is not None
            curr_veh[v.id] = (
                v.tramo,
                int(v.carril),
                float(v.pos),
                float(v.vel),
                str(v.tipo),
                str(v.ruta),
                in_cross,
                str(v.origen_tramo),
            )
            prev = self._prev_veh.get(v.id)

            # (a) Presencia en un acceso monitoreado (zona visual de cola equivalente a cámara)
            aid_now = self.sim_to_acc.get(v.tramo)
            if aid_now is not None and not in_cross:
                largo_now = float((sim.tramos.get(v.tramo) or {}).get("largo", 150.0))
                en_zona_cola = (float(v.pos) >= max(0.0, largo_now - self.zona_cola_m)) or (
                    float(v.vel) < 2.0
                )
                self.win_seen_veh[aid_now][v.id] = str(v.tipo)
                self.win_lane_veh[aid_now][int(v.carril)].add(v.id)
                self.win_all_seen_veh[v.id] = str(v.tipo)

                if en_zona_cola:
                    in_acc_now[aid_now].add(v.id)
                    if v.id not in self.win_arrived_ids[aid_now]:
                        self.win_arrived_ids[aid_now].add(v.id)
                        if estado_acc[aid_now] == "verde":
                            self.win_arrivals_green[aid_now] += 1

                if estado_acc[aid_now] in ("rojo", "amarillo") and float(v.vel) < self.v_stop_ms:
                    self.win_red_stopped_s[aid_now][v.id] += dt

            # (b) Cruce de línea de parada (interpolación sub-tick equivalente a 30 FPS)
            if prev is not None:
                prev_tramo, prev_carril, ppos, _pvel, _ptipo, prev_ruta, prev_cross, _porig = prev
                aid_prev = self.sim_to_acc.get(prev_tramo)
                crossed_now = (
                    aid_prev is not None
                    and (not prev_cross)
                    and ((v.tramo != prev_tramo) or in_cross)
                )
                if crossed_now and v.id not in self.win_crossed_ids[aid_prev]:
                    largo_prev = float((sim.tramos.get(prev_tramo) or {}).get("largo", 150.0))
                    dist_to_line = max(0.0, largo_prev - float(ppos))
                    extra_dist = (
                        float(v.crossing.get("dist", 0.0))
                        if (in_cross and v.crossing)
                        else float(v.pos)
                    )
                    step_disp = max(0.5, dist_to_line + max(0.0, extra_dist))
                    frac = max(0.0, min(1.0, dist_to_line / step_disp))
                    t_cross = round((t_rel - dt) + frac * dt, 3)

                    self.win_crossed_ids[aid_prev].add(v.id)
                    self.win_crossings[aid_prev].append(
                        (t_cross, v.id, prev_carril, estado_acc[aid_prev])
                    )
                    # Resolver destino real O–D del viraje ejecutado
                    dest_cand = (
                        str(v.crossing.get("destino", ""))
                        if in_cross and v.crossing
                        else (v.tramo if v.tramo != prev_tramo else prev_ruta)
                    )
                    eid = self._resolver_salida_real(dest_cand) or self._resolver_salida_real(v.ruta)
                    if eid is not None:
                        self.win_od_counts[aid_prev][eid] += 1

            # (c) Ingreso a una de las 5 salidas monitoreadas
            eid_now = self.sim_to_exit.get(v.tramo)
            if eid_now is not None and not in_cross:
                if prev is None or prev[0] != v.tramo:
                    self.win_exit_ids[eid_now].add(v.id)

        for aid in self.acc_to_sim:
            self.win_retained_end[aid] = in_acc_now[aid] - self.win_crossed_ids[aid]

        self._prev_veh = curr_veh
        self._last_t = cur_t

    def _green_intervals(self, states: list[str], dt: float) -> list[tuple[float, float, int, int]]:
        intervals: list[tuple[float, float, int, int]] = []
        n = len(states)
        i = 0
        while i < n:
            if states[i] != "verde":
                i += 1
                continue
            j = i + 1
            while j < n and states[j] == "verde":
                j += 1
            intervals.append((round(i * dt, 2), round(j * dt, 2), i, j - 1))
            i = j
        return intervals

    def exportar_fases_ventana(self, clip_entry: dict[str, Any]) -> dict[int, dict[str, Any]]:
        """Devuelve un diccionario `{1: p1, 2: p2, 3: p3, 4: p4, 5: p5, 6: p6}` con el
        **mismo esquema exacto** que `cv_pipeline` Fases 1..6 v3, para reutilizar directamente
        `phase7_export_report.py`.
        """
        dt = float(getattr(self.sim, "dt", 1))
        dur_s = max(1.0, self.win_duration_s)
        min_factor = dur_s / 60.0

        # --- Fase 1 ---
        type_counts = {"auto": 0, "bus": 0, "camion": 0, "moto": 0}
        for tp in self.win_all_seen_veh.values():
            if tp in type_counts:
                type_counts[tp] += 1
        p1 = {
            "vehiculos_totales": len(self.win_all_seen_veh),
            "tipo_vehiculo": type_counts,
        }

        # --- Fases 2, 3, 4, 5, 6 por acceso ---
        p2_acc: dict[str, Any] = {}
        p3_acc: dict[str, Any] = {}
        p4_acc: dict[str, Any] = {}
        p5_acc: dict[str, Any] = {}
        p6_acc: dict[str, Any] = {}
        matriz_od: dict[str, dict[str, dict[str, Any]]] = {}

        all_lane_pop: dict[str, dict[str, Any]] = {}
        all_stopped_durations: list[float] = []
        tot_green_arr = 0
        tot_arr = 0
        tot_discharged = 0
        tot_retained = 0
        sat_vals: list[float] = []
        ge_vals: list[float] = []
        hw_vals: list[float] = []
        tot_active_lanes = 0
        tot_cal_lanes = 0
        tot_in_lanes = 0

        for acc in self.approaches:
            aid = str(acc["id"])
            sim_t = self.acc_to_sim.get(aid)
            n_cal = max(1, int(self.sim.carriles_totales.get(sim_t, len(acc["carriles"]))) if sim_t else len(acc["carriles"]))
            tot_cal_lanes += n_cal

            # Fase 2: carriles y popularidad
            acc_veh_cnt = len(self.win_seen_veh[aid])
            tot_in_lanes += acc_veh_cnt
            acc_pop: dict[str, dict[str, Any]] = {}
            active_c = 0
            best_lane_name = "Sin flujo"
            best_lane_cnt = -1
            for c_idx in range(n_cal):
                cnt_c = len(self.win_lane_veh[aid].get(c_idx, set()))
                if cnt_c > 0:
                    active_c += 1
                lname = (
                    str(acc["carriles"][c_idx]["nombre"])
                    if c_idx < len(acc["carriles"])
                    else f"{aid} P{c_idx + 1}"
                )
                lid = (
                    str(acc["carriles"][c_idx]["id"])
                    if c_idx < len(acc["carriles"])
                    else f"{aid}_p{c_idx + 1}"
                )
                pct_c = round((cnt_c / acc_veh_cnt) * 100.0, 2) if acc_veh_cnt > 0 else 0.0
                acc_pop[lid] = {"nombre": lname, "vehiculos": cnt_c, "porcentaje": pct_c}
                all_lane_pop[lid] = {"nombre": lname, "vehiculos": cnt_c, "porcentaje": pct_c}
                if cnt_c > best_lane_cnt and cnt_c > 0:
                    best_lane_cnt = cnt_c
                    best_lane_name = lname

            tot_active_lanes += active_c
            p2_acc[aid] = {
                "nombre": str(acc.get("nombre", aid)),
                "cantidad_carriles": active_c,
                "carriles_calibrados": n_cal,
                "vehiculos_en_carriles": acc_veh_cnt,
                "popularidad_pista": acc_pop,
                "pista_mas_popular": best_lane_name,
            }

            # Matriz O–D para este acceso
            allowed = acc.get("movimientos_permitidos") or [str(ex["id"]) for ex in self.exits]
            tot_od_a = sum(self.win_od_counts[aid].get(eid, 0) for eid in allowed)
            matriz_od[aid] = {
                eid: {
                    "vehiculos": self.win_od_counts[aid].get(eid, 0),
                    "porcentaje": round((self.win_od_counts[aid].get(eid, 0) / tot_od_a) * 100.0, 2)
                    if tot_od_a > 0
                    else 0.0,
                }
                for eid in allowed
            }

            # Fase 3: semáforo exacto (verde / amarillo / rojo)
            states = self.win_signal_states[aid]
            g_s = round(sum(1 for s in states if s == "verde") * dt, 2)
            y_s = round(sum(1 for s in states if s == "amarillo") * dt, 2)
            r_s = round(sum(1 for s in states if s == "rojo") * dt, 2)
            p3_acc[aid] = {
                "luz_verde_seg": g_s,
                "luz_amarilla_seg": y_s,
                "luz_roja_seg": r_s,
                "metodo_semaforo": "simulador_exacto",
                "confianza_optica_hsv": 1.0,
                "secuencia_estados": [],
            }

            # Fase 4: llegadas en verde y detención promedio en rojo/amarillo (>= 1.0 s)
            stopped_valid = [s for s in self.win_red_stopped_s[aid].values() if s >= 1.0]
            all_stopped_durations.extend(stopped_valid)
            det_prom = round(float(np.mean(stopped_valid)), 2) if stopped_valid else 0.0
            arr_g = self.win_arrivals_green[aid]
            arr_tot = len(self.win_arrived_ids[aid])
            tot_green_arr += arr_g
            tot_arr += arr_tot
            p4_acc[aid] = {
                "vehiculos_llegan_en_verde": arr_g,
                "tiempo_detencion_promedio_seg": det_prom,
                "llegadas_totales_acceso": arr_tot,
                "vehiculos_detenidos_en_rojo": len(stopped_valid),
            }

            # Fase 5: flujo vehicular y demanda
            disch = len(self.win_crossed_ids[aid])
            ret = len(self.win_retained_end[aid])
            tot_discharged += disch
            tot_retained += ret
            f_min = round(disch / min_factor, 2)
            f_hr = round(f_min * 60.0, 2)
            d_min = round((disch + ret) / min_factor, 2)
            d_hr = round(d_min * 60.0, 2)
            p5_acc[aid] = {
                "vehiculos_descargados": disch,
                "vehiculos_retenidos_cola_final": ret,
                "flujo_vehicular": {"veh_min": f_min, "veh_hora": f_hr},
                "demanda": {"veh_min": d_min, "veh_hora": d_hr},
                "cruces_linea_parada": [
                    {"track_id": vid, "timestamp_sec": ts, "carril": c_i}
                    for (ts, vid, c_i, _est) in self.win_crossings[aid]
                ],
            }

            # Fase 6: verde efectivo HCM y flujo de saturación HCM por carril / pelotón
            g_intervals = self._green_intervals(states, dt)
            eff_g = 0.0
            per_lane_hws: list[float] = []
            for t_ini, t_fin, idx_ini, _idx_fin in g_intervals:
                g_dur = t_fin - t_ini
                loss = 0.0
                if t_ini > 0.5:
                    loss += self.l1_startup_s
                if t_fin < (dur_s - 0.5):
                    loss += self.l2_clearance_s
                eff_g += max(0.0, g_dur - loss)

                seg_cross = [
                    (ts, c_i)
                    for (ts, _vid, c_i, est) in self.win_crossings[aid]
                    if est == "verde" and t_ini <= ts <= t_fin
                ]
                if len(seg_cross) < 2:
                    continue

                by_lane: dict[int, list[float]] = defaultdict(list)
                all_ts: list[float] = []
                for ts, c_i in seg_cross:
                    by_lane[c_i].append(ts)
                    all_ts.append(ts)

                seg_hws: list[float] = []
                for times in by_lane.values():
                    times.sort()
                    if len(times) <= self.n_discard_startup:
                        continue
                    for k in range(self.n_discard_startup, len(times)):
                        hw = times[k] - times[k - 1]
                        if self.h_min_s <= hw <= self.h_max_s:
                            seg_hws.append(hw)

                if not seg_hws and len(all_ts) >= max(3, self.n_discard_startup + 1):
                    all_ts.sort()
                    lanes_seg = max(1, len(by_lane))
                    s_idx = min(len(all_ts) - 1, max(1, self.n_discard_startup))
                    for k in range(s_idx, len(all_ts)):
                        comp_hw = (all_ts[k] - all_ts[k - 1]) * lanes_seg
                        if self.h_min_s <= comp_hw <= self.h_max_s:
                            seg_hws.append(comp_hw)

                per_lane_hws.extend(seg_hws)

            eff_g = round(eff_g, 2)
            ge_vals.append(eff_g)
            if per_lane_hws:
                mean_hw = float(np.mean(per_lane_hws))
                sat_flow: float | None = round((3600.0 / mean_hw) * n_cal, 2)
                hw_out: float | None = round(mean_hw, 3)
                g_ratio = eff_g / max(dur_s, 1.0)
                cap_h: float | None = round(sat_flow * g_ratio, 2) if g_ratio > 0 else 0.0
                vc_r: float | None = round(d_hr / cap_h, 3) if (cap_h and cap_h > 0) else None
                sat_vals.append(sat_flow)
                hw_vals.append(mean_hw)
            else:
                sat_flow = None
                hw_out = None
                cap_h = None
                vc_r = None

            p6_acc[aid] = {
                "carriles_calibrados": n_cal,
                "flujo_de_saturacion": sat_flow,
                "tiempo_verde_efectivo_seg": eff_g,
                "headway_saturacion_promedio_seg": hw_out,
                "muestras_headway_saturado": len(per_lane_hws),
                "capacidad_veh_h": cap_h,
                "grado_saturacion_vc": vc_r,
            }

        # Salidas monitoreadas (Fase 5)
        p5_sal: dict[str, Any] = {}
        for ex in self.exits:
            eid = str(ex["id"])
            cnt_e = len(self.win_exit_ids[eid])
            ex_min = round(cnt_e / min_factor, 2)
            p5_sal[eid] = {
                "nombre": str(ex.get("nombre", eid)),
                "carriles_calibrados": int(ex.get("carriles_calibrados", 1)),
                "vehiculos_salida": cnt_e,
                "flujo_veh_min": ex_min,
                "flujo_veh_hora": round(ex_min * 60.0, 2),
            }

        best_glob = (
            max(all_lane_pop.values(), key=lambda x: x["vehiculos"])["nombre"]
            if tot_in_lanes > 0 and all_lane_pop
            else "Sin flujo"
        )
        p2 = {
            "cantidad_carriles": tot_active_lanes,
            "carriles_calibrados": tot_cal_lanes,
            "vehiculos_en_carriles": tot_in_lanes,
            "popularidad_pista": all_lane_pop,
            "pista_mas_popular": best_glob,
            "por_acceso": p2_acc,
            "matriz_od": matriz_od,
        }
        p3 = {
            "luz_verde_seg": round(float(np.mean([v["luz_verde_seg"] for v in p3_acc.values()])), 2),
            "luz_amarilla_seg": round(float(np.mean([v["luz_amarilla_seg"] for v in p3_acc.values()])), 2),
            "luz_roja_seg": round(float(np.mean([v["luz_roja_seg"] for v in p3_acc.values()])), 2),
            "metodo_semaforo": "simulador_exacto",
            "por_acceso": p3_acc,
        }
        p4 = {
            "vehiculos_llegan_en_verde": tot_green_arr,
            "tiempo_detencion_promedio_seg": round(float(np.mean(all_stopped_durations)), 2)
            if all_stopped_durations
            else 0.0,
            "llegadas_totales_acceso": tot_arr,
            "vehiculos_detenidos_en_rojo": len(all_stopped_durations),
            "por_acceso": p4_acc,
        }
        tot_f_min = round(tot_discharged / min_factor, 2)
        tot_d_min = round((tot_discharged + tot_retained) / min_factor, 2)
        p5 = {
            "vehiculos_descargados": tot_discharged,
            "vehiculos_retenidos_cola_final": tot_retained,
            "flujo_vehicular": {"veh_min": tot_f_min, "veh_hora": round(tot_f_min * 60.0, 2)},
            "demanda": {"veh_min": tot_d_min, "veh_hora": round(tot_d_min * 60.0, 2)},
            "por_acceso": p5_acc,
            "por_salida": p5_sal,
        }
        p6 = {
            "flujo_de_saturacion": round(sum(sat_vals), 2) if sat_vals else None,
            "tiempo_verde_efectivo_seg": round(float(np.mean(ge_vals)), 2) if ge_vals else 0.0,
            "headway_saturacion_promedio_seg": round(float(np.mean(hw_vals)), 3) if hw_vals else None,
            "por_acceso": p6_acc,
        }
        return {1: p1, 2: p2, 3: p3, 4: p4, 5: p5, 6: p6}


# =============================================================================
# CARGA DE PERFIL REAL Y EJECUCIÓN PROGRAMÁTICA / CLI DE SIMULACIONES
# =============================================================================

def _load_real_clip_demands(real_csv: Path) -> dict[int, dict[str, float]]:
    """Lee las demandas observadas por clip (`clip_index -> {sim_tramo: veh_h}`) desde el CSV real."""
    out: dict[int, dict[str, float]] = {}
    if not real_csv.exists():
        return out
    with real_csv.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            if (row.get("tipo_fila") or "").strip() != "CLIP":
                continue
            try:
                cidx = int(float(row["clip_index"]))
            except (KeyError, ValueError):
                continue
            d_map: dict[str, float] = {}
            for aid, sim_t in APPROACH_SIM_MAP.items():
                val_raw = (row.get(f"{aid}_flujo_h") or row.get(f"{aid}_demanda_h") or "").strip()
                if val_raw:
                    try:
                        d_map[sim_t] = max(0.0, float(val_raw))
                    except ValueError:
                        pass
            if d_map:
                out[cidx] = d_map
    return out


def evaluar_simulacion(
    config: dict[str, Any],
    cambios: dict[str, Any] | None = None,
    geometry: dict[str, Any] | None = None,
    manifest_entries: list[dict[str, Any]] | None = None,
    warmup_sec: int = 180,
    window_sec: int = 60,
    seed: int = 42,
    peak_demand_multiplier: float = 1.0,
    usar_perfil_real: bool = False,
    real_dir: Path | None = None,
    output_dir: Path = RESULTS_DIR,
    etiqueta: str = "Escenario Simulado",
) -> dict[str, Any]:
    """API Python reutilizable: ejecuta una simulación completa con rutas/intervenciones,
    calcula las mismas métricas que `data_final/` y genera todos los reportes + comparación.
    """
    ensure_pipeline_dirs()
    geom = geometry or read_json(GEOMETRY_CONFIG_PATH)
    entries = manifest_entries or load_manifest(MANIFEST_PATH)
    real_csv_path, real_json_path = resolve_real_paths(real_dir)

    sim = Simulador(copy.deepcopy(config), seed=seed)
    if cambios:
        sim.aplicar_cambios(copy.deepcopy(cambios))

    # Si se pide `--perfil-real`, ajustar también la composición vehicular real observada
    real_clip_demands: dict[int, dict[str, float]] = {}
    if usar_perfil_real:
        real_clip_demands = _load_real_clip_demands(real_csv_path)
        if real_json_path.exists():
            real_obs = read_json(real_json_path)
            comp = real_obs.get("composicion_vehicular")
            if isinstance(comp, dict) and comp:
                sim.aplicar_cambios({"probabilidad_tipo": comp})

    dt = float(getattr(sim, "dt", 1))
    warmup_steps = max(0, int(round(warmup_sec / dt)))
    win_steps = max(1, int(round(window_sec / dt)))
    base_entradas = dict(sim.entradas)

    print(
        f"[Simulación] {etiqueta} | Seed={seed} | Warmup={warmup_sec}s | "
        f"Ventanas={len(entries)}×{window_sec}s | PerfilReal={'Sí' if usar_perfil_real else 'No'}"
    )
    for _ in range(warmup_steps):
        sim.paso()

    monitor = MonitorMultiAccesoSimulado(sim, geometry=geom)
    monitor.sincronizar_estado_inicial()

    phases_all: dict[int, dict[str, Any]] = {p: {} for p in range(1, 7)}
    for entry in entries:
        idx = int(entry["index"])
        key = str(idx)

        if usar_perfil_real and idx in real_clip_demands:
            sim.aplicar_cambios({"entradas": dict(real_clip_demands[idx])})
        elif peak_demand_multiplier != 1.0:
            mult = peak_demand_multiplier if entry.get("es_hora_punta") else 1.0
            sim.aplicar_cambios(
                {"entradas": {k: round(v * mult, 1) for k, v in base_entradas.items()}}
            )

        monitor.reiniciar_ventana()
        for _ in range(win_steps):
            sim.paso()
            monitor.registrar_paso()

        win_phases = monitor.exportar_fases_ventana(entry)
        for p_num in range(1, 7):
            phases_all[p_num][key] = win_phases[p_num]

    # Consolidación usando exactamente las funciones de Fase 7 v3
    from cv_pipeline.phase7_export_report import consolidate_clip_rows

    clip_rows, approach_rows, od_rows = consolidate_clip_rows(entries, geom, phases_all)
    approaches = iter_approaches(geom)
    exits = iter_exits(geom)
    schema = _build_columns_schema(approaches, exits)
    numeric_keys = [c[0] for c in schema if c[2]]
    summary_rows, peak_block, ordered_blocks = compute_block_statistics(clip_rows, numeric_keys)

    output_dir.mkdir(parents=True, exist_ok=True)
    sim_csv = output_dir / "analisis_simulado_mut.csv"
    sim_xlsx = output_dir / "analisis_simulado_mut.xlsx"
    sim_json = output_dir / "flujos_simulados_mut.json"

    export_csv(sim_csv, schema, clip_rows, summary_rows)
    export_excel(sim_xlsx, schema, clip_rows, summary_rows, approach_rows, od_rows, ordered_blocks, peak_block)

    sim_obs = build_observed_flows_json(geom, clip_rows, approach_rows, od_rows, peak_block)
    met_final = sim.metricas()
    sim_obs["origen_datos"] = "simulacion"
    sim_obs["etiqueta"] = etiqueta
    sim_obs["seed"] = seed
    sim_obs["perfil_real_aplicado"] = usar_perfil_real
    sim_obs["kpis_simulador"] = {
        "completados": met_final["completados"],
        "velocidad_prom_kmh": met_final["velocidad_prom_kmh"],
        "demora_prom_s_por_vehiculo": met_final["demora_prom_s_por_vehiculo"],
        "los_global": met_final["los_global"],
        "tiempo_viaje_prom_s_por_persona": met_final["tiempo_viaje_prom_s_por_persona"],
        "demora_prom_s_por_persona": met_final["demora_prom_s_por_persona"],
        "tiempos_od": met_final["tiempos_od"],
    }
    atomic_write_json(sim_json, sim_obs)

    print(f"[Simulación] Bloque pico simulado: {peak_block} (#{PEAK_BLOCK_SUMMARY_HEX})")
    print(f"[Simulación] CSV:  {sim_csv}")
    print(f"[Simulación] XLSX: {sim_xlsx}")
    print(f"[Simulación] JSON: {sim_json}")

    comp_res = generate_comparison_report(
        real_csv=real_csv_path,
        real_json=real_json_path,
        sim_csv=sim_csv,
        sim_json=sim_json,
        out_csv=output_dir / "comparacion_real_vs_simulado.csv",
        out_xlsx=output_dir / "comparacion_real_vs_simulado.xlsx",
        out_json=output_dir / "comparacion_real_vs_simulado.json",
    )

    return {
        "sim_csv": str(sim_csv),
        "sim_xlsx": str(sim_xlsx),
        "sim_json": str(sim_json),
        "flujos_simulados": sim_obs,
        "comparacion": comp_res,
    }


# =============================================================================
# COMPARADOR REAL (`data_final/`) VS. SIMULADO (GEH + ERROR % + 4 HOJAS EXCEL)
# =============================================================================

def _load_summary_means_from_csv(csv_path: Path) -> dict[str, dict[str, float | None]]:
    means_by_block: dict[str, dict[str, float | None]] = {}
    if not csv_path.exists():
        return means_by_block
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            tipo = (row.get("tipo_fila") or "").strip()
            if tipo in ("RESUMEN_PROMEDIO", "GLOBAL_PROMEDIO"):
                block = (row.get("bloque_horario") or "").strip()
                parsed: dict[str, float | None] = {}
                for k, v in row.items():
                    if k is None:
                        continue
                    vc = (v or "").strip()
                    if vc == "":
                        parsed[k] = None
                    else:
                        try:
                            parsed[k] = float(vc)
                        except ValueError:
                            pass
                means_by_block[block] = parsed
    return means_by_block


def generate_comparison_report(
    real_csv: Path | None = None,
    real_json: Path | None = None,
    sim_csv: Path = RESULTS_DIR / "analisis_simulado_mut.csv",
    sim_json: Path = RESULTS_DIR / "flujos_simulados_mut.json",
    out_csv: Path = RESULTS_DIR / "comparacion_real_vs_simulado.csv",
    out_xlsx: Path = RESULTS_DIR / "comparacion_real_vs_simulado.xlsx",
    out_json: Path = RESULTS_DIR / "comparacion_real_vs_simulado.json",
) -> dict[str, Any]:
    """Compara lado a lado los resultados simulados contra los reales (`data_final/`),
    calculando error absoluto, error relativo (%) y estadístico GEH por acceso y salida.
    """
    default_r_csv, default_r_json = resolve_real_paths()
    real_csv = real_csv or default_r_csv
    real_json = real_json or default_r_json

    sim_means = _load_summary_means_from_csv(sim_csv)
    if not sim_means:
        raise FileNotFoundError(
            f"No se encontraron resultados simulados en {sim_csv}. Ejecuta primero la simulación."
        )
    real_means = _load_summary_means_from_csv(real_csv)
    real_obs = read_json(real_json) if real_json.exists() else {}
    sim_obs = read_json(sim_json) if sim_json.exists() else {}
    has_real = bool(real_means or real_obs)

    # 1) Comparación por acceso con GEH (flujo, demanda, verde, rojo, detención)
    access_rows: list[dict[str, Any]] = []
    geh_list: list[float] = []
    for aid in ("apoquindo_in", "tobalaba_in", "nueva_providencia_in"):
        r_acc = (real_obs.get("por_acceso") or {}).get(aid, {})
        s_acc = (sim_obs.get("por_acceso") or {}).get(aid, {})
        r_flujo = r_acc.get("flujo_prom_veh_h")
        s_flujo = s_acc.get("flujo_prom_veh_h")
        r_dem = r_acc.get("demanda_prom_veh_h")
        s_dem = s_acc.get("demanda_prom_veh_h")
        geh_f, est_f = calcular_geh(s_flujo, r_flujo)
        geh_d, est_d = calcular_geh(s_dem, r_dem)
        if geh_f is not None:
            geh_list.append(geh_f)
        err_f = (
            round(((s_flujo - r_flujo) / r_flujo) * 100.0, 2)
            if (r_flujo and s_flujo is not None)
            else None
        )
        access_rows.append(
            {
                "acceso": aid,
                "tramo_simulador": APPROACH_SIM_MAP.get(aid, ""),
                "real_flujo_h": r_flujo,
                "sim_flujo_h": s_flujo,
                "error_flujo_pct": err_f,
                "geh_flujo": geh_f,
                "estado_geh": est_f,
                "real_demanda_h": r_dem,
                "sim_demanda_h": s_dem,
                "geh_demanda": geh_d,
                "real_verde_s": r_acc.get("verde_prom_s"),
                "sim_verde_s": s_acc.get("verde_prom_s"),
                "real_detencion_s": r_acc.get("detencion_prom_s"),
                "sim_detencion_s": s_acc.get("detencion_prom_s"),
            }
        )

    # 2) Comparación de salidas y matriz O–D
    exit_od_rows: list[dict[str, Any]] = []
    for eid in ("encomenderos_out", "tajamar_out", "nueva_providencia_out", "apoquindo_out", "tobalaba_sur_out"):
        r_e = ((real_obs.get("por_salida") or {}).get(eid) or {}).get("flujo_prom_veh_h")
        s_e = ((sim_obs.get("por_salida") or {}).get(eid) or {}).get("flujo_prom_veh_h")
        geh_e, est_e = calcular_geh(s_e, r_e)
        err_e = round(((s_e - r_e) / r_e) * 100.0, 2) if (r_e and s_e is not None) else None
        exit_od_rows.append(
            {
                "tipo": "SALIDA (veh/h)",
                "par_o_eje": eid,
                "real_valor": r_e,
                "sim_valor": s_e,
                "diferencia": round(s_e - r_e, 2) if (r_e is not None and s_e is not None) else None,
                "error_pct": err_e,
                "geh": geh_e,
                "estado": est_e,
            }
        )

    for aid, dests in (sim_obs.get("matriz_od") or {}).items():
        for eid, s_info in dests.items():
            r_p = (((real_obs.get("matriz_od") or {}).get(aid) or {}).get(eid) or {}).get("probabilidad")
            s_p = s_info.get("probabilidad")
            r_pct = round(r_p * 100.0, 1) if r_p is not None else None
            s_pct = round(s_p * 100.0, 1) if s_p is not None else None
            diff_pp = round(s_pct - r_pct, 1) if (r_pct is not None and s_pct is not None) else None
            exit_od_rows.append(
                {
                    "tipo": "VIRAJE O-D (%)",
                    "par_o_eje": f"{aid} -> {eid}",
                    "real_valor": r_pct,
                    "sim_valor": s_pct,
                    "diferencia": diff_pp,
                    "error_pct": None,
                    "geh": None,
                    "estado": "OK" if (diff_pp is not None and abs(diff_pp) <= 15.0) else "REVISAR",
                }
            )

    # 3) Comparación global y por bloque horario
    blocks_raw = (set(sim_means.keys()) | set(real_means.keys())) - {"GLOBAL"}
    ordered_blocks = sorted(blocks_raw, key=lambda b: int(b.split(":")[0])) + ["GLOBAL"]

    comp_rows: list[dict[str, Any]] = []
    for block in ordered_blocks:
        r_data = real_means.get(block, {})
        s_data = sim_means.get(block, {})
        for m_key, m_label, note in COMPARISON_GLOBAL_METRICS:
            r_val = r_data.get(m_key) if has_real else None
            s_val = s_data.get(m_key)
            diff_abs = round(s_val - r_val, 2) if (r_val is not None and s_val is not None) else None
            err_pct = (
                round(((s_val - r_val) / r_val) * 100.0, 2)
                if (r_val is not None and s_val is not None and abs(r_val) > 1e-6)
                else None
            )
            geh_v, geh_est = (
                calcular_geh(s_val, r_val)
                if (m_key.endswith("_h") or m_key.endswith("_hora"))
                else (None, "")
            )
            comp_rows.append(
                {
                    "bloque_horario": block,
                    "metrica_key": m_key,
                    "metrica": m_label,
                    "real_promedio": round(r_val, 2) if r_val is not None else None,
                    "simulado_promedio": round(s_val, 2) if s_val is not None else None,
                    "diferencia_sim_menos_real": diff_abs,
                    "error_relativo_pct": err_pct,
                    "geh": geh_v,
                    "estado": geh_est if geh_est else ("Comparado" if diff_abs is not None else "Sin dato"),
                    "nota_metodologica": note,
                }
            )

    # Exportar CSV comparativo
    csv_headers = [
        "bloque_horario", "metrica_key", "metrica", "real_promedio", "simulado_promedio",
        "diferencia_sim_menos_real", "error_relativo_pct", "geh", "estado", "nota_metodologica",
    ]
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=csv_headers)
        writer.writeheader()
        for row in comp_rows:
            writer.writerow({k: ("" if row[k] is None else row[k]) for k in csv_headers})

    # Exportar Excel comparativo (4 hojas ejecutivas)
    wb = Workbook()
    header_fill = PatternFill(fill_type="solid", start_color="1B365D", end_color="1B365D")
    global_fill = PatternFill(fill_type="solid", start_color="EAF2F8", end_color="EAF2F8")
    ok_fill = PatternFill(fill_type="solid", start_color="E9F7EF", end_color="E9F7EF")
    warn_fill = PatternFill(fill_type="solid", start_color="FEF9E7", end_color="FEF9E7")
    bad_fill = PatternFill(fill_type="solid", start_color="FADBD8", end_color="FADBD8")

    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    reg_font = Font(name="Calibri", size=10, color="1C2833")
    bold_font = Font(name="Calibri", size=10, bold=True, color="1C2833")
    thin = Side(style="thin", color="D5D8DC")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    def write_table(ws: Any, headers_spec: list[tuple[str, str]], rows_in: list[dict[str, Any]]) -> None:
        ws.freeze_panes = "A2"
        ws.append([lbl for _, lbl in headers_spec])
        ws.row_dimensions[1].height = 26
        for c_i in range(1, len(headers_spec) + 1):
            c = ws.cell(row=1, column=c_i)
            c.fill = header_fill
            c.font = header_font
            c.alignment = Alignment(horizontal="center", vertical="center")
            c.border = border

        for r_i, item in enumerate(rows_in, start=2):
            for c_i, (k, _) in enumerate(headers_spec, start=1):
                val = item.get(k)
                cell = ws.cell(row=r_i, column=c_i, value=val)
                cell.border = border
                cell.font = bold_font if item.get("bloque_horario") == "GLOBAL" else reg_font
                if isinstance(val, (int, float)):
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                    cell.number_format = "0.00"
                else:
                    cell.alignment = Alignment(horizontal="left", vertical="center")

                if k in ("estado_geh", "estado") and val in ("CALIBRADO", "OK"):
                    cell.fill = ok_fill
                    cell.font = bold_font
                elif k in ("estado_geh", "estado") and val in ("ACEPTABLE", "REVISAR"):
                    cell.fill = warn_fill
                elif k in ("estado_geh", "estado") and val == "DESCALIBRADO":
                    cell.fill = bad_fill
                    cell.font = bold_font
                elif item.get("bloque_horario") == "GLOBAL":
                    cell.fill = global_fill
            ws.row_dimensions[r_i].height = 20

        for col_idx, col_cells in enumerate(ws.columns, start=1):
            max_len = max((len(str(c.value or "")) for c in col_cells), default=10)
            ws.column_dimensions[get_column_letter(col_idx)].width = min(max(max_len + 3, 13), 44)

    ws_acc = wb.active
    ws_acc.title = "Resumen_Accesos_GEH"
    write_table(
        ws_acc,
        [
            ("acceso", "Acceso Real (CV)"),
            ("tramo_simulador", "Tramo Simulador"),
            ("real_flujo_h", "Real Flujo (v/h)"),
            ("sim_flujo_h", "Sim Flujo (v/h)"),
            ("error_flujo_pct", "Error Flujo (%)"),
            ("geh_flujo", "GEH Flujo"),
            ("estado_geh", "Calibración GEH"),
            ("real_demanda_h", "Real Demanda (v/h)"),
            ("sim_demanda_h", "Sim Demanda (v/h)"),
            ("geh_demanda", "GEH Demanda"),
            ("real_verde_s", "Real Verde (s)"),
            ("sim_verde_s", "Sim Verde (s)"),
            ("real_detencion_s", "Real Detenc. (s)"),
            ("sim_detencion_s", "Sim Detenc. (s)"),
        ],
        access_rows,
    )

    ws_glob = wb.create_sheet(title="Comparacion_Global")
    glob_cols = [
        ("bloque_horario", "Bloque"),
        ("metrica", "Métrica"),
        ("real_promedio", "Real Prom. (CV)"),
        ("simulado_promedio", "Simulado Prom."),
        ("diferencia_sim_menos_real", "Diferencia (Sim-Real)"),
        ("error_relativo_pct", "Error (%)"),
        ("geh", "GEH"),
        ("estado", "Estado"),
        ("nota_metodologica", "Nota"),
    ]
    write_table(ws_glob, glob_cols, [r for r in comp_rows if r["bloque_horario"] == "GLOBAL"])

    ws_sal = wb.create_sheet(title="Comparacion_Salidas_OD")
    write_table(
        ws_sal,
        [
            ("tipo", "Tipo"),
            ("par_o_eje", "Salida / Movimiento O-D"),
            ("real_valor", "Real (CV)"),
            ("sim_valor", "Simulado"),
            ("diferencia", "Diferencia"),
            ("error_pct", "Error (%)"),
            ("geh", "GEH"),
            ("estado", "Estado"),
        ],
        exit_od_rows,
    )

    ws_blk = wb.create_sheet(title="Comparacion_Por_Bloque")
    write_table(ws_blk, glob_cols, [r for r in comp_rows if r["bloque_horario"] != "GLOBAL"])

    out_xlsx.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(out_xlsx))

    geh_prom = round(float(np.mean(geh_list)), 2) if geh_list else None
    pct_cal = round(
        (sum(1 for g in geh_list if g < 5.0) / len(geh_list)) * 100.0, 1
    ) if geh_list else 0.0

    summary_json = {
        "has_real": has_real,
        "fuente_real_csv": str(real_csv),
        "fuente_real_json": str(real_json),
        "fuente_sim_json": str(sim_json),
        "geh_promedio_accesos": geh_prom,
        "pct_accesos_calibrados_geh5": pct_cal,
        "por_acceso": access_rows,
        "salidas_y_od": exit_od_rows,
        "global": [r for r in comp_rows if r["bloque_horario"] == "GLOBAL"],
    }
    atomic_write_json(out_json, summary_json)

    print(f"[Comparador] Fuente real: {real_csv.parent.name}/ | GEH prom. accesos: {geh_prom} ({pct_cal}% < 5)")
    for ar in access_rows:
        print(
            f"  - {ar['acceso']:21s}: Real={ar['real_flujo_h']} v/h | Sim={ar['sim_flujo_h']} v/h | "
            f"GEH={ar['geh_flujo']} [{ar['estado_geh']}]"
        )
    print(f"[Comparador] CSV:  {out_csv}")
    print(f"[Comparador] XLSX: {out_xlsx}")
    print(f"[Comparador] JSON: {out_json}")
    return summary_json


# =============================================================================
# CLI
# =============================================================================

def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Monitor comparable v3 multi-acceso: calcula métricas CV en rutas simuladas y compara contra data_final/."
    )
    ap.add_argument("--escenario", type=Path, default=DEFAULT_SCENARIO_PATH, help="Escenario JSON del simulador.")
    ap.add_argument(
        "--cambios",
        type=str,
        default=None,
        help="Ruta a archivo JSON o cadena JSON inline de intervenciones (rutas, semáforos, carriles).",
    )
    ap.add_argument(
        "--preset",
        type=str,
        default=None,
        help="Preset opcional de visualizador.py (normal, hora_punta, cierre_apoquindo, sin_virajes_tobalaba).",
    )
    ap.add_argument("--warmup", type=int, default=180, help="Segundos de calentamiento previo (default: 180).")
    ap.add_argument("--ventana", type=int, default=60, help="Duración de cada ventana en segundos (default: 60).")
    ap.add_argument("--seed", type=int, default=42, help="Semilla reproducible (default: 42).")
    ap.add_argument("--factor-punta", type=float, default=1.0, help="Multiplicador demanda en 18:00-19:00.")
    ap.add_argument(
        "--perfil-real",
        action="store_true",
        help="Alimenta cada ventana con la demanda y composición vehicular real de los 30 clips en data_final/.",
    )
    ap.add_argument("--real-dir", type=Path, default=None, help="Carpeta con datos reales (default: data_final/).")
    ap.add_argument("--salida-dir", type=Path, default=RESULTS_DIR, help="Carpeta de salida (default: resultados/).")
    ap.add_argument("--solo-comparar", action="store_true", help="Solo regenera la comparación sin re-simular.")
    return ap.parse_args()


def main() -> int:
    configure_console_utf8()
    ensure_pipeline_dirs()
    args = parse_args()

    print("=" * 78)
    print("  MONITOR COMPARABLE v3 (RUTAS SIMULADAS VS. REALES MUT)")
    print("=" * 78)

    if args.solo_comparar:
        r_csv, r_json = resolve_real_paths(args.real_dir)
        generate_comparison_report(
            real_csv=r_csv,
            real_json=r_json,
            sim_csv=args.salida_dir / "analisis_simulado_mut.csv",
            sim_json=args.salida_dir / "flujos_simulados_mut.json",
            out_csv=args.salida_dir / "comparacion_real_vs_simulado.csv",
            out_xlsx=args.salida_dir / "comparacion_real_vs_simulado.xlsx",
            out_json=args.salida_dir / "comparacion_real_vs_simulado.json",
        )
        return 0

    config = read_json(args.escenario)
    cambios: dict[str, Any] = {}
    etiqueta = config.get("nombre", args.escenario.name)

    if args.preset:
        from visualizador import PRESETS
        if args.preset not in PRESETS:
            raise ValueError(f"Preset '{args.preset}' no existe. Opciones: {', '.join(PRESETS.keys())}")
        cambios.update(copy.deepcopy(PRESETS[args.preset].get("cambios") or {}))
        etiqueta = f"{etiqueta} [{PRESETS[args.preset]['nombre']}]"

    if args.cambios:
        import json as _json
        raw_c = args.cambios.strip()
        if raw_c.startswith("{"):
            cambios.update(_json.loads(raw_c))
            etiqueta = f"{etiqueta} + cambios_inline"
        else:
            p_cambios = Path(raw_c)
            cambios.update(_json.loads(p_cambios.read_text(encoding="utf-8-sig")))
            etiqueta = f"{etiqueta} + {p_cambios.name}"

    evaluar_simulacion(
        config=config,
        cambios=cambios or None,
        warmup_sec=args.warmup,
        window_sec=args.ventana,
        seed=args.seed,
        peak_demand_multiplier=args.factor_punta,
        usar_perfil_real=args.perfil_real,
        real_dir=args.real_dir,
        output_dir=args.salida_dir,
        etiqueta=etiqueta,
    )
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
