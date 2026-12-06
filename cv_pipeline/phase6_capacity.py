"""Fase 6 (v3) — Flujo de Saturación, Verde Efectivo y Capacidad HCM Multi-Acceso.

Calcula por cada acceso real (`apoquindo_in` 3p, `tobalaba_in` 2p, `nueva_providencia_in` 3p)
y consolidado para la intersección:
  1. `flujo_de_saturacion`: tasa máxima de descarga (veh/h de verde) por headways HCM
     en cola descargando durante fases `VERDE`, usando el número real de pistas del acceso.
  2. `tiempo_verde_efectivo_seg`: verde real descontando pérdidas de arranque (`l1`) y despeje (`l2`).
  3. `capacidad_veh_h` y `grado_saturacion_vc` (`demanda / capacidad`).
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path
import time
from typing import Any

import numpy as np

from cv_pipeline.phase2_lanes import assign_dominant_lanes_for_clip
from cv_pipeline.phase5_flow_demand import compute_flow_and_demand_for_clip
from cv_pipeline.utils import (
    GEOMETRY_CONFIG_PATH,
    MANIFEST_PATH,
    atomic_write_json,
    ensure_pipeline_dirs,
    iter_approaches,
    load_manifest,
    phase_output_path,
    read_json,
    track_cache_path,
)


def _compute_capacity_for_approach(
    duration_sec: float,
    calibrated_lanes: int,
    active_lanes: int,
    crossings: list[dict[str, Any]],
    sequence: list[dict[str, Any]],
    track_to_lane: dict[str, str],
    demand_veh_h: float,
    params: dict[str, Any],
) -> dict[str, Any]:
    n_discard = int(params.get("vehiculos_descartados_arranque", 2))
    l1_startup = float(params.get("perdida_arranque_seg", 2.0))
    l2_clearance = float(params.get("perdida_despeje_seg", 1.5))
    h_min = float(params.get("headway_saturacion_min_seg", 0.65))
    h_max = float(params.get("headway_saturacion_max_seg", 4.5))

    green_intervals = [seg for seg in sequence if seg.get("estado") == "VERDE"]

    # 1) Tiempo en verde efectivo
    effective_green_sec = 0.0
    for seg in green_intervals:
        g_dur = float(seg["duracion_seg"])
        t_ini = float(seg["inicio_seg"])
        t_fin = float(seg["fin_seg"])
        loss = 0.0
        if t_ini > 0.5:
            loss += l1_startup
        if t_fin < (duration_sec - 0.5):
            loss += l2_clearance
        effective_green_sec += max(0.0, g_dur - loss)
    effective_green_sec = round(effective_green_sec, 2)

    # 2) Flujo de saturación HCM por carril + respaldo multi-carril en pelotón
    per_lane_headways: list[float] = []
    eff_lanes = max(1, active_lanes)

    for seg in green_intervals:
        t_ini = float(seg["inicio_seg"])
        t_fin = float(seg["fin_seg"])
        seg_crossings = [c for c in crossings if t_ini <= float(c["timestamp_sec"]) <= t_fin]
        if len(seg_crossings) < 2:
            continue

        by_lane: dict[str, list[float]] = defaultdict(list)
        all_times: list[float] = []
        for c in seg_crossings:
            ts = float(c["timestamp_sec"])
            all_times.append(ts)
            lid = track_to_lane.get(str(c["track_id"]))
            if lid:
                by_lane[lid].append(ts)

        seg_lane_hws: list[float] = []
        for times in by_lane.values():
            times.sort()
            if len(times) <= n_discard:
                continue
            for idx in range(n_discard, len(times)):
                hw = times[idx] - times[idx - 1]
                if h_min <= hw <= h_max:
                    seg_lane_hws.append(hw)

        # Respaldo multi-carril si el pelotón cruzó repartido entre pistas activas de esta fase
        if not seg_lane_hws and len(all_times) >= max(3, n_discard + 1):
            all_times.sort()
            lanes_in_seg = max(1, len(by_lane) if by_lane else eff_lanes)
            start_idx = min(len(all_times) - 1, max(1, n_discard))
            for idx in range(start_idx, len(all_times)):
                comp_hw = (all_times[idx] - all_times[idx - 1]) * lanes_in_seg
                if h_min <= comp_hw <= h_max:
                    seg_lane_hws.append(comp_hw)

        per_lane_headways.extend(seg_lane_hws)

    if per_lane_headways:
        mean_hw = float(np.mean(per_lane_headways))
        sat_per_lane = 3600.0 / mean_hw
        sat_flow: float | None = round(sat_per_lane * max(1, calibrated_lanes), 2)
        hw_out: float | None = round(mean_hw, 3)
        green_ratio = effective_green_sec / max(duration_sec, 1.0)
        cap_veh_h: float | None = round(sat_flow * green_ratio, 2) if green_ratio > 0 else 0.0
        vc_ratio: float | None = (
            round(demand_veh_h / cap_veh_h, 3) if (cap_veh_h and cap_veh_h > 0) else None
        )
    else:
        sat_flow = None
        hw_out = None
        cap_veh_h = None
        vc_ratio = None

    return {
        "carriles_calibrados": calibrated_lanes,
        "flujo_de_saturacion": sat_flow,
        "tiempo_verde_efectivo_seg": effective_green_sec,
        "headway_saturacion_promedio_seg": hw_out,
        "muestras_headway_saturado": len(per_lane_headways),
        "capacidad_veh_h": cap_veh_h,
        "grado_saturacion_vc": vc_ratio,
    }


def compute_saturation_and_effective_green(
    track_data: dict[str, Any],
    light_metrics: dict[str, Any],
    geometry: dict[str, Any],
    lane_metrics: dict[str, Any] | None = None,
    flow_metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Calcula capacidad, saturación y verde efectivo por acceso y consolidado."""
    duration_sec = max(1.0, float(track_data["clip_meta"]["duration_sec"]))
    params = geometry["parametros_ingenieria"]

    if lane_metrics is None:
        lane_metrics = assign_dominant_lanes_for_clip(track_data, geometry)
    if flow_metrics is None:
        flow_metrics = compute_flow_and_demand_for_clip(track_data, geometry)

    track_to_lane: dict[str, str] = lane_metrics.get("track_a_carril", {})
    lanes_by_acc = lane_metrics.get("por_acceso") or {}
    lights_by_acc = light_metrics.get("por_acceso") or {}
    flows_by_acc = flow_metrics.get("por_acceso") or {}

    approaches = iter_approaches(geometry)
    por_acceso: dict[str, Any] = {}

    sat_vals: list[float] = []
    ge_vals: list[float] = []
    hw_vals: list[float] = []
    total_samples = 0

    for acc in approaches:
        aid = str(acc["id"])
        cal_lanes = max(1, len(acc["carriles"]))
        act_lanes = max(1, int((lanes_by_acc.get(aid) or {}).get("cantidad_carriles") or cal_lanes))
        seq = (lights_by_acc.get(aid) or {}).get("secuencia_estados", light_metrics.get("secuencia_estados", []))
        acc_flow = flows_by_acc.get(aid) or {}
        crossings = acc_flow.get("cruces_linea_parada", [])
        demand_hr = float((acc_flow.get("demanda") or {}).get("veh_hora", 0.0))

        m_acc = _compute_capacity_for_approach(
            duration_sec=duration_sec,
            calibrated_lanes=cal_lanes,
            active_lanes=act_lanes,
            crossings=crossings,
            sequence=seq,
            track_to_lane=track_to_lane,
            demand_veh_h=demand_hr,
            params=params,
        )
        por_acceso[aid] = m_acc
        ge_vals.append(m_acc["tiempo_verde_efectivo_seg"])
        total_samples += m_acc["muestras_headway_saturado"]
        if m_acc["flujo_de_saturacion"] is not None:
            sat_vals.append(float(m_acc["flujo_de_saturacion"]))
        if m_acc["headway_saturacion_promedio_seg"] is not None:
            hw_vals.append(float(m_acc["headway_saturacion_promedio_seg"]))

    return {
        "flujo_de_saturacion": round(sum(sat_vals), 2) if sat_vals else None,
        "tiempo_verde_efectivo_seg": round(float(np.mean(ge_vals)), 2) if ge_vals else 0.0,
        "headway_saturacion_promedio_seg": round(float(np.mean(hw_vals)), 3) if hw_vals else None,
        "muestras_headway_saturado": total_samples,
        "por_acceso": por_acceso,
    }


def run_phase6(
    clip_indices: set[int] | None = None,
    manifest_path: Path = MANIFEST_PATH,
    geometry_path: Path = GEOMETRY_CONFIG_PATH,
) -> dict[str, Any]:
    """Ejecuta la Fase 6 v3 usando salidas de Fases 2, 3 y 5."""
    t_phase = time.perf_counter()
    ensure_pipeline_dirs()
    geometry = read_json(geometry_path)
    entries = load_manifest(manifest_path, clip_indices=clip_indices)

    p3_path = phase_output_path(3)
    if not p3_path.exists():
        raise FileNotFoundError(
            f"No existe salida de Fase 3 ({p3_path}). Ejecuta Fase 3 antes de Fase 6."
        )
    phase3_all = read_json(p3_path)
    phase2_all = read_json(phase_output_path(2)) if phase_output_path(2).exists() else {}
    phase5_all = read_json(phase_output_path(5)) if phase_output_path(5).exists() else {}

    results_by_clip: dict[str, Any] = {}
    if phase_output_path(6).exists():
        try:
            results_by_clip = read_json(phase_output_path(6))
        except Exception:
            results_by_clip = {}

    for entry in entries:
        idx = int(entry["index"])
        key = str(idx)
        tpath = track_cache_path(idx)
        if not tpath.exists():
            raise FileNotFoundError(f"Falta caché de Fase 1 para Clip #{idx:02d}: {tpath}")
        if key not in phase3_all:
            raise KeyError(f"Faltan métricas de Fase 3 para Clip #{idx:02d}.")

        track_data = read_json(tpath)
        metrics = compute_saturation_and_effective_green(
            track_data=track_data,
            light_metrics=phase3_all[key],
            geometry=geometry,
            lane_metrics=phase2_all.get(key),
            flow_metrics=phase5_all.get(key),
        )
        results_by_clip[key] = metrics

        sat_str = (
            f"{metrics['flujo_de_saturacion']:6.0f} veh/h-verde"
            if metrics["flujo_de_saturacion"] is not None
            else "Sin cola saturada"
        )
        print(
            f"  [Fase 6] Clip #{idx:02d} ({entry['horario_completo']}) -> "
            f"Saturación={sat_str} | Verde efectivo prom.={metrics['tiempo_verde_efectivo_seg']:5.2f}s"
        )

    atomic_write_json(phase_output_path(6), results_by_clip)
    print(f"[Fase 6 v3] Fase completada en {time.perf_counter() - t_phase:.2f}s.")
    return results_by_clip


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fase 6 v3: Flujo de saturación y verde efectivo HCM multi-acceso."
    )
    parser.parse_args()
    run_phase6()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
