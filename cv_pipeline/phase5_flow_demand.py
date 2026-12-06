"""Fase 5 (v3) — Flujo Vehicular de Descarga, Demanda por Acceso y Flujo por Salida.

Calcula de forma desagregada por cada acceso real (`apoquindo_in`, `tobalaba_in`,
`nueva_providencia_in`), por cada eje de salida (`encomenderos_out`, `tajamar_out`,
`nueva_providencia_out`, `apoquindo_out`, `tobalaba_sur_out`) y consolidado:
  1. `flujo_vehicular`: tasa efectiva de descarga que cruza `linea_parada` (veh/min y veh/h).
  2. `demanda`: descarga + vehículos retenidos en `zona_cola` al cierre del clip (veh/min y veh/h).
  3. `por_salida`: flujos medidos en las 5 compuertas de salida del cruce.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path
import time
from typing import Any

from cv_pipeline.utils import (
    GEOMETRY_CONFIG_PATH,
    MANIFEST_PATH,
    atomic_write_json,
    ensure_pipeline_dirs,
    iter_approaches,
    iter_exits,
    load_manifest,
    phase_output_path,
    point_in_polygon,
    read_json,
    segment_crossing_fraction,
    track_cache_path,
)


def detect_stop_line_crossings_for_approach(
    tracks: dict[int, list[dict[str, Any]]],
    approach: dict[str, Any],
) -> list[dict[str, Any]]:
    """Detecta cada cruce único de `linea_parada` en sentido de avance para UN acceso."""
    stop_a = tuple(approach["linea_parada"][0])
    stop_b = tuple(approach["linea_parada"][1])
    queue_poly = approach["zona_cola"]
    discharge_poly = approach["zona_descarga"]
    flow_dir = (float(approach["vector_flujo_esperado"][0]), float(approach["vector_flujo_esperado"][1]))

    crossings: list[dict[str, Any]] = []
    for tid, obs_list in tracks.items():
        crossed_ts: float | None = None
        crossed_frame: int | None = None

        # 1) Cruce geométrico exacto del segmento `linea_parada`
        for k in range(1, len(obs_list)):
            p1 = tuple(obs_list[k - 1].get("punto_base") or obs_list[k - 1]["centroide"])
            p2 = tuple(obs_list[k].get("punto_base") or obs_list[k]["centroide"])
            alpha = segment_crossing_fraction(p1, p2, stop_a, stop_b, expected_direction=flow_dir)
            if alpha is not None:
                t1 = float(obs_list[k - 1]["timestamp_sec"])
                t2 = float(obs_list[k]["timestamp_sec"])
                f1 = int(obs_list[k - 1]["frame_id"])
                f2 = int(obs_list[k]["frame_id"])
                crossed_ts = round(t1 + alpha * (t2 - t1), 3)
                crossed_frame = int(round(f1 + alpha * (f2 - f1)))
                break

        # 2) Respaldo por transición directa `zona_cola -> zona_descarga`
        if crossed_ts is None:
            saw_in_queue = False
            last_queue_obs: dict[str, Any] | None = None
            for obs in obs_list:
                pt = tuple(obs.get("punto_base") or obs["centroide"])
                if point_in_polygon(pt, queue_poly):
                    saw_in_queue = True
                    last_queue_obs = obs
                elif saw_in_queue and point_in_polygon(pt, discharge_poly) and last_queue_obs is not None:
                    p_prev = last_queue_obs.get("punto_base") or last_queue_obs["centroide"]
                    dx = pt[0] - float(p_prev[0])
                    dy = pt[1] - float(p_prev[1])
                    if (dx * flow_dir[0] + dy * flow_dir[1]) > 0.0:
                        t1 = float(last_queue_obs["timestamp_sec"])
                        t2 = float(obs["timestamp_sec"])
                        crossed_ts = round(0.5 * (t1 + t2), 3)
                        crossed_frame = int(round(0.5 * (int(last_queue_obs["frame_id"]) + int(obs["frame_id"]))))
                        break

        if crossed_ts is not None and crossed_frame is not None:
            crossings.append(
                {
                    "track_id": tid,
                    "timestamp_sec": crossed_ts,
                    "frame_id": crossed_frame,
                }
            )

    crossings.sort(key=lambda item: float(item["timestamp_sec"]))
    return crossings


def detect_stop_line_crossings(
    track_data: dict[str, Any],
    geometry: dict[str, Any],
    approach_id: str | None = None,
) -> list[dict[str, Any]]:
    """Compatibilidad: detecta cruces para un acceso específico o el primero definido."""
    tracks: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for rec in track_data.get("records", []):
        tracks[int(rec["track_id"])].append(rec)
    for obs_list in tracks.values():
        obs_list.sort(key=lambda r: int(r["frame_id"]))

    approaches = iter_approaches(geometry)
    target = next((a for a in approaches if a["id"] == approach_id), approaches[0])
    return detect_stop_line_crossings_for_approach(tracks, target)


def _detect_exit_crossings(
    tracks: dict[int, list[dict[str, Any]]],
    exit_cfg: dict[str, Any],
) -> int:
    """Cuenta vehículos únicos que descargan por la compuerta/zona de una salida."""
    fvec = (float(exit_cfg["vector_flujo_esperado"][0]), float(exit_cfg["vector_flujo_esperado"][1]))
    has_line = len(exit_cfg.get("linea_salida", [])) == 2
    ga = tuple(exit_cfg["linea_salida"][0]) if has_line else (0.0, 0.0)
    gb = tuple(exit_cfg["linea_salida"][1]) if has_line else (0.0, 0.0)
    zona = exit_cfg.get("zona_salida")

    counted = 0
    for obs_list in tracks.values():
        crossed = False
        if has_line:
            for k in range(1, len(obs_list)):
                p1 = tuple(obs_list[k - 1].get("punto_base") or obs_list[k - 1]["centroide"])
                p2 = tuple(obs_list[k].get("punto_base") or obs_list[k]["centroide"])
                if segment_crossing_fraction(p1, p2, ga, gb, expected_direction=fvec) is not None:
                    crossed = True
                    break
        if not crossed and zona:
            hits = 0
            for obs in obs_list:
                pt = tuple(obs.get("punto_base") or obs["centroide"])
                if point_in_polygon(pt, zona):
                    vx, vy = float(obs.get("vx_px_s", 0.0)), float(obs.get("vy_px_s", 0.0))
                    if (vx * fvec[0] + vy * fvec[1]) >= -5.0:
                        hits += 1
            if hits >= 2:
                crossed = True
        if crossed:
            counted += 1
    return counted


def compute_flow_and_demand_for_clip(
    track_data: dict[str, Any],
    geometry: dict[str, Any],
) -> dict[str, Any]:
    """Calcula flujo y demanda por cada acceso, por cada salida y totales del cruce."""
    meta = track_data["clip_meta"]
    duration_sec = max(1.0, float(meta["duration_sec"]))
    minutes_factor = duration_sec / 60.0
    tail_threshold_sec = max(0.0, duration_sec - 2.0)

    tracks: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for rec in track_data.get("records", []):
        tracks[int(rec["track_id"])].append(rec)
    for obs_list in tracks.values():
        obs_list.sort(key=lambda r: int(r["frame_id"]))

    approaches = iter_approaches(geometry)
    exits = iter_exits(geometry)

    por_acceso: dict[str, Any] = {}
    all_crossings: list[dict[str, Any]] = []
    tot_discharged = 0
    tot_retained = 0

    for acc in approaches:
        aid = str(acc["id"])
        crossings = detect_stop_line_crossings_for_approach(tracks, acc)
        crossed_ids = {int(c["track_id"]) for c in crossings}
        discharged = len(crossed_ids)

        queue_poly = acc["zona_cola"]
        retained_ids: set[int] = set()
        for tid, obs_list in tracks.items():
            if tid in crossed_ids:
                continue
            for obs in obs_list:
                if float(obs["timestamp_sec"]) >= tail_threshold_sec:
                    pt = tuple(obs.get("punto_base") or obs["centroide"])
                    if point_in_polygon(pt, queue_poly):
                        retained_ids.add(tid)
                        break

        retained = len(retained_ids)
        attempting = discharged + retained
        f_min = round(discharged / minutes_factor, 2)
        f_hr = round(f_min * 60.0, 2)
        d_min = round(attempting / minutes_factor, 2)
        d_hr = round(d_min * 60.0, 2)

        por_acceso[aid] = {
            "vehiculos_descargados": discharged,
            "vehiculos_retenidos_cola_final": retained,
            "flujo_vehicular": {"veh_min": f_min, "veh_hora": f_hr},
            "demanda": {"veh_min": d_min, "veh_hora": d_hr},
            "cruces_linea_parada": crossings,
        }
        tot_discharged += discharged
        tot_retained += retained
        for c in crossings:
            all_crossings.append({**c, "acceso": aid})

    all_crossings.sort(key=lambda item: float(item["timestamp_sec"]))

    por_salida: dict[str, Any] = {}
    for ex in exits:
        eid = str(ex["id"])
        cnt_ex = _detect_exit_crossings(tracks, ex)
        ex_min = round(cnt_ex / minutes_factor, 2)
        por_salida[eid] = {
            "nombre": str(ex.get("nombre", eid)),
            "carriles_calibrados": int(ex.get("carriles_calibrados", 1)),
            "vehiculos_salida": cnt_ex,
            "flujo_veh_min": ex_min,
            "flujo_veh_hora": round(ex_min * 60.0, 2),
        }

    tot_f_min = round(tot_discharged / minutes_factor, 2)
    tot_d_min = round((tot_discharged + tot_retained) / minutes_factor, 2)

    return {
        "vehiculos_descargados": tot_discharged,
        "vehiculos_retenidos_cola_final": tot_retained,
        "flujo_vehicular": {
            "veh_min": tot_f_min,
            "veh_hora": round(tot_f_min * 60.0, 2),
        },
        "demanda": {
            "veh_min": tot_d_min,
            "veh_hora": round(tot_d_min * 60.0, 2),
        },
        "cruces_linea_parada": all_crossings,
        "por_acceso": por_acceso,
        "por_salida": por_salida,
    }


def run_phase5(
    clip_indices: set[int] | None = None,
    manifest_path: Path = MANIFEST_PATH,
    geometry_path: Path = GEOMETRY_CONFIG_PATH,
) -> dict[str, Any]:
    """Ejecuta la Fase 5 v3 sobre todos los clips cacheados."""
    t_phase = time.perf_counter()
    ensure_pipeline_dirs()
    geometry = read_json(geometry_path)
    entries = load_manifest(manifest_path, clip_indices=clip_indices)

    results_by_clip: dict[str, Any] = {}
    if phase_output_path(5).exists():
        try:
            results_by_clip = read_json(phase_output_path(5))
        except Exception:
            results_by_clip = {}

    for entry in entries:
        idx = int(entry["index"])
        tpath = track_cache_path(idx)
        if not tpath.exists():
            raise FileNotFoundError(f"Falta caché de Fase 1 para Clip #{idx:02d}: {tpath}")

        track_data = read_json(tpath)
        metrics = compute_flow_and_demand_for_clip(track_data, geometry)
        results_by_clip[str(idx)] = metrics

        acc_str = " | ".join(
            f"{aid}:{info['flujo_vehicular']['veh_hora']:.0f}v/h"
            for aid, info in metrics["por_acceso"].items()
        )
        print(
            f"  [Fase 5] Clip #{idx:02d} ({entry['horario_completo']}) -> "
            f"Total={metrics['flujo_vehicular']['veh_hora']:5.0f} veh/h ({acc_str})"
        )

    atomic_write_json(phase_output_path(5), results_by_clip)
    print(f"[Fase 5 v3] Fase completada en {time.perf_counter() - t_phase:.2f}s.")
    return results_by_clip


def main() -> int:
    parser = argparse.ArgumentParser(description="Fase 5 v3: Flujo vehicular y demanda multi-acceso.")
    parser.parse_args()
    run_phase5()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
