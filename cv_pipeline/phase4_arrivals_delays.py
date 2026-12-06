"""Fase 4 (v3) — Llegadas en Verde y Demora Promedio de Detención Multi-Acceso.

Calcula por cada acceso real (`apoquindo_in`, `tobalaba_in`, `nueva_providencia_in`) y global:
  1. `vehiculos_llegan_en_verde`: vehículos que cruzan `linea_entrada_cola` o ingresan a
     `zona_cola` mientras el semáforo de ESE acceso está en estado `VERDE`.
  2. `tiempo_detencion_promedio_seg`: tiempo promedio (s) detenido
     (`velocidad_px_s < umbral_detencion_px_s`) dentro de `zona_cola` en `AMARILLO`/`ROJO`,
     calculado estrictamente con `timestamp_sec`.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path
import time
from typing import Any

import numpy as np

from cv_pipeline.phase3_traffic_lights import state_at_time
from cv_pipeline.utils import (
    GEOMETRY_CONFIG_PATH,
    MANIFEST_PATH,
    atomic_write_json,
    ensure_pipeline_dirs,
    iter_approaches,
    load_manifest,
    phase_output_path,
    point_in_polygon,
    read_json,
    segment_crossing_fraction,
    track_cache_path,
)


def _compute_for_approach(
    tracks: dict[int, list[dict[str, Any]]],
    approach: dict[str, Any],
    sequence: list[dict[str, Any]],
    default_dt: float,
    v_stop: float,
) -> tuple[dict[str, Any], list[float]]:
    entry_a = tuple(approach["linea_entrada_cola"][0])
    entry_b = tuple(approach["linea_entrada_cola"][1])
    queue_poly = approach["zona_cola"]
    flow_dir = (float(approach["vector_flujo_esperado"][0]), float(approach["vector_flujo_esperado"][1]))

    arrivals_in_green = 0
    total_arrivals = 0
    stopped_durations: list[float] = []

    for obs_list in tracks.values():
        if not obs_list:
            continue

        # 1) Instante exacto de llegada al acceso
        arrival_ts: float | None = None
        for k in range(1, len(obs_list)):
            p1 = tuple(obs_list[k - 1].get("punto_base") or obs_list[k - 1]["centroide"])
            p2 = tuple(obs_list[k].get("punto_base") or obs_list[k]["centroide"])
            alpha = segment_crossing_fraction(p1, p2, entry_a, entry_b, expected_direction=flow_dir)
            if alpha is not None:
                t1 = float(obs_list[k - 1]["timestamp_sec"])
                t2 = float(obs_list[k]["timestamp_sec"])
                arrival_ts = t1 + alpha * (t2 - t1)
                break

        if arrival_ts is None:
            first_obs = obs_list[0]
            t0_obs = float(first_obs["timestamp_sec"])
            pt0 = tuple(first_obs.get("punto_base") or first_obs["centroide"])
            if t0_obs > 1.0 and point_in_polygon(pt0, queue_poly):
                vx = float(first_obs.get("vx_px_s", 0.0))
                vy = float(first_obs.get("vy_px_s", 0.0))
                if (vx * flow_dir[0] + vy * flow_dir[1]) >= -5.0:
                    arrival_ts = t0_obs

        if arrival_ts is not None:
            total_arrivals += 1
            if state_at_time(sequence, arrival_ts) == "VERDE":
                arrivals_in_green += 1

        # 2) Tiempo de detención dentro de `zona_cola` en ROJO/AMARILLO
        stopped_sec = 0.0
        for k, obs in enumerate(obs_list):
            pt = tuple(obs.get("punto_base") or obs["centroide"])
            if not point_in_polygon(pt, queue_poly):
                continue
            speed = float(obs["velocidad_px_s"])
            if speed >= v_stop:
                continue

            ts_cur = float(obs["timestamp_sec"])
            sig_state = state_at_time(sequence, ts_cur)
            if sig_state in ("ROJO", "AMARILLO"):
                if k > 0:
                    dt = ts_cur - float(obs_list[k - 1]["timestamp_sec"])
                    dt = min(max(dt, 0.0), max(1.5, default_dt * 3.0))
                else:
                    dt = default_dt
                stopped_sec += dt

        if stopped_sec >= 1.0:
            stopped_durations.append(stopped_sec)

    avg_stop = round(float(np.mean(stopped_durations)), 2) if stopped_durations else 0.0
    return (
        {
            "vehiculos_llegan_en_verde": arrivals_in_green,
            "tiempo_detencion_promedio_seg": avg_stop,
            "llegadas_totales_acceso": total_arrivals,
            "vehiculos_detenidos_en_rojo": len(stopped_durations),
        },
        stopped_durations,
    )


def compute_arrivals_and_delays_for_clip(
    track_data: dict[str, Any],
    light_metrics: dict[str, Any],
    geometry: dict[str, Any],
) -> dict[str, Any]:
    """Calcula llegadas en verde y demora de detención por acceso y total."""
    meta = track_data["clip_meta"]
    fps = float(meta["fps"])
    stride = max(1, int(meta.get("frame_stride", 1)))
    default_dt = stride / max(fps, 1e-6)
    v_stop = float(geometry["parametros_ingenieria"]["umbral_detencion_px_s"])

    tracks: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for rec in track_data.get("records", []):
        tracks[int(rec["track_id"])].append(rec)
    for obs_list in tracks.values():
        obs_list.sort(key=lambda r: float(r["timestamp_sec"]))

    approaches = iter_approaches(geometry)
    lights_by_acc = light_metrics.get("por_acceso") or {}
    fallback_seq = light_metrics.get("secuencia_estados", [])

    por_acceso: dict[str, Any] = {}
    all_stopped: list[float] = []
    tot_green_arr = 0
    tot_arr = 0

    for acc in approaches:
        aid = str(acc["id"])
        seq = (lights_by_acc.get(aid) or {}).get("secuencia_estados", fallback_seq)
        m_acc, stopped_list = _compute_for_approach(
            tracks=tracks,
            approach=acc,
            sequence=seq,
            default_dt=default_dt,
            v_stop=v_stop,
        )
        por_acceso[aid] = m_acc
        all_stopped.extend(stopped_list)
        tot_green_arr += m_acc["vehiculos_llegan_en_verde"]
        tot_arr += m_acc["llegadas_totales_acceso"]

    avg_stop_global = round(float(np.mean(all_stopped)), 2) if all_stopped else 0.0
    return {
        "vehiculos_llegan_en_verde": tot_green_arr,
        "tiempo_detencion_promedio_seg": avg_stop_global,
        "llegadas_totales_acceso": tot_arr,
        "vehiculos_detenidos_en_rojo": len(all_stopped),
        "por_acceso": por_acceso,
    }


def run_phase4(
    clip_indices: set[int] | None = None,
    manifest_path: Path = MANIFEST_PATH,
    geometry_path: Path = GEOMETRY_CONFIG_PATH,
) -> dict[str, Any]:
    """Ejecuta la Fase 4 v3 cruzando `cache_tracks/` con la salida multi-acceso de Fase 3."""
    t_phase = time.perf_counter()
    ensure_pipeline_dirs()
    geometry = read_json(geometry_path)
    entries = load_manifest(manifest_path, clip_indices=clip_indices)

    p3_path = phase_output_path(3)
    if not p3_path.exists():
        raise FileNotFoundError(
            f"No existe salida de Fase 3 ({p3_path}). Ejecuta Fase 3 antes de Fase 4."
        )
    phase3_all = read_json(p3_path)

    results_by_clip: dict[str, Any] = {}
    if phase_output_path(4).exists():
        try:
            results_by_clip = read_json(phase_output_path(4))
        except Exception:
            results_by_clip = {}

    for entry in entries:
        idx = int(entry["index"])
        tpath = track_cache_path(idx)
        if not tpath.exists():
            raise FileNotFoundError(f"Falta caché de Fase 1 para Clip #{idx:02d}: {tpath}")
        if str(idx) not in phase3_all:
            raise KeyError(f"Faltan métricas de Fase 3 para Clip #{idx:02d}.")

        track_data = read_json(tpath)
        metrics = compute_arrivals_and_delays_for_clip(
            track_data=track_data,
            light_metrics=phase3_all[str(idx)],
            geometry=geometry,
        )
        results_by_clip[str(idx)] = metrics

        print(
            f"  [Fase 4] Clip #{idx:02d} ({entry['horario_completo']}) -> "
            f"Llegan en verde: {metrics['vehiculos_llegan_en_verde']:3d}/{metrics['llegadas_totales_acceso']:3d} | "
            f"Detención prom.: {metrics['tiempo_detencion_promedio_seg']:5.2f}s"
        )

    atomic_write_json(phase_output_path(4), results_by_clip)
    print(f"[Fase 4 v3] Fase completada en {time.perf_counter() - t_phase:.2f}s.")
    return results_by_clip


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fase 4 v3: Llegadas en verde y demora de detención multi-acceso."
    )
    parser.parse_args()
    run_phase4()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
