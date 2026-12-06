"""Fase 3 (v3) — Estado y Tiempos del Semáforo Multi-Acceso (Cruces + Flujo + HSV Opcional).

Correcciones clave respecto a v2:
  1. Calcula tiempos de semáforo (`luz_verde_seg`, `luz_amarilla_seg`, `luz_roja_seg`,
     `secuencia_estados`) de forma **independiente para cada acceso real**
     (`apoquindo_in`, `tobalaba_in`, `nueva_providencia_in`).
  2. Usa los **cruces efectivos de `linea_parada`** en dirección del flujo como señal
     directa de fase `VERDE` (ventana ±1.5 s), evitando falsos 60 s de rojo cuando hubo descarga.
  3. Elimina la emisión continua de `AMARILLO` por velocidad intermedia (que producía
     amarillos irreales de 20–30 s): clasifica binariamente `VERDE` vs `ROJO`, suaviza
     con mediana y asigna el tiempo de amarillo calibrado (`3.0 s`) exclusivamente en
     transiciones reales `VERDE -> ROJO`.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path
import time
from typing import Any

import cv2
import numpy as np
from scipy.ndimage import median_filter  # type: ignore[import-not-found]

from cv_pipeline.utils import (
    CLIPS_DIR,
    GEOMETRY_CONFIG_PATH,
    MANIFEST_PATH,
    atomic_write_json,
    distance_point_to_segment,
    ensure_pipeline_dirs,
    iter_approaches,
    load_manifest,
    phase_output_path,
    point_in_polygon,
    read_json,
    segment_crossing_fraction,
    track_cache_path,
)

STATE_RED = 0
STATE_YELLOW = 1
STATE_GREEN = 2
STATE_NAMES: dict[int, str] = {
    STATE_RED: "ROJO",
    STATE_YELLOW: "AMARILLO",
    STATE_GREEN: "VERDE",
}

LIGHT_SAMPLE_FPS: float = 2.0


def _smooth_states_median(states: np.ndarray, fps: float, window_sec: float) -> np.ndarray:
    """Aplica filtro de mediana temporal (escalado en segundos reales) y elimina micro-pulsos."""
    if len(states) == 0:
        return states
    kernel = max(3, int(round(window_sec * fps)))
    if kernel % 2 == 0:
        kernel += 1
    smoothed = median_filter(states.astype(np.int32), size=kernel, mode="nearest")

    min_run = max(2, int(round(2.0 * fps)))
    result = smoothed.copy()
    n = len(result)
    i = 0
    while i < n:
        j = i + 1
        while j < n and result[j] == result[i]:
            j += 1
        if (j - i) < min_run:
            replacement = result[i - 1] if i > 0 else (result[j] if j < n else result[i])
            result[i:j] = replacement
        i = j
    return result


def analyze_hsv_roi_video(
    clip_path: Path,
    roi: dict[str, Any],
    total_frames: int,
    video_fps: float,
    sample_fps: float = LIGHT_SAMPLE_FPS,
) -> tuple[np.ndarray, float]:
    """Muestrea la ROI óptica del semáforo a `sample_fps` (2 FPS) usando `cap.grab()`."""
    x1, y1 = int(roi.get("x1", 0)), int(roi.get("y1", 0))
    x2, y2 = int(roi.get("x2", 0)), int(roi.get("y2", 0))
    n_total = max(1, int(total_frames))
    raw_states = np.full(n_total, -1, dtype=np.int32)
    if x2 <= x1 or y2 <= y1:
        return raw_states, 0.0

    light_stride = max(1, int(round(video_fps / max(sample_fps, 0.5))))
    cap = cv2.VideoCapture(str(clip_path))
    if not cap.isOpened():
        return raw_states, 0.0

    sampled_count = 0
    confident_samples = 0
    idx = 0
    try:
        while idx < n_total:
            if not cap.grab():
                break
            if idx % light_stride == 0:
                ok_ret, frame = cap.retrieve()
                if not ok_ret or frame is None:
                    break
                sampled_count += 1
                h_img, w_img = frame.shape[:2]
                cx1, cy1 = max(0, min(x1, w_img - 1)), max(0, min(y1, h_img - 1))
                cx2, cy2 = max(cx1 + 1, min(x2, w_img)), max(cy1 + 1, min(y2, h_img))
                crop = frame[cy1:cy2, cx1:cx2]
                if crop.size > 0:
                    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
                    area = float(crop.shape[0] * crop.shape[1])

                    mask_r1 = cv2.inRange(hsv, np.array([0, 95, 115]), np.array([12, 255, 255]))
                    mask_r2 = cv2.inRange(hsv, np.array([168, 95, 115]), np.array([180, 255, 255]))
                    red_score = float(cv2.countNonZero(cv2.bitwise_or(mask_r1, mask_r2))) / area

                    mask_y = cv2.inRange(hsv, np.array([15, 95, 125]), np.array([36, 255, 255]))
                    yellow_score = float(cv2.countNonZero(mask_y)) / area

                    mask_g = cv2.inRange(hsv, np.array([40, 85, 105]), np.array([96, 255, 255]))
                    green_score = float(cv2.countNonZero(mask_g)) / area

                    scores = [red_score, yellow_score, green_score]
                    ordered = sorted(scores, reverse=True)
                    if ordered[0] >= 0.015 and ordered[0] >= (ordered[1] * 1.35 + 0.004):
                        raw_states[idx : min(n_total, idx + light_stride)] = int(np.argmax(scores))
                        confident_samples += 1
            idx += 1
    finally:
        cap.release()

    base_conf = confident_samples / max(sampled_count, 1)
    valid_vals = set(int(v) for v in raw_states if v >= 0)
    if len(valid_vals) <= 1 and base_conf < 0.85:
        base_conf *= 0.4
    return raw_states, round(float(base_conf), 3)


def _fill_unknown_states(raw: np.ndarray, default_state: int = STATE_RED) -> np.ndarray:
    """Rellena frames con valor -1 heredando el estado observado más cercano."""
    filled = raw.copy()
    valid_idx = np.flatnonzero(filled >= 0)
    if len(valid_idx) == 0:
        filled[:] = default_state
        return filled

    first_valid = int(valid_idx[0])
    filled[:first_valid] = filled[first_valid]
    for i in range(first_valid + 1, len(filled)):
        if filled[i] < 0:
            filled[i] = filled[i - 1]
    return filled


def infer_states_for_approach(
    track_data: dict[str, Any],
    approach: dict[str, Any],
    params: dict[str, Any],
) -> np.ndarray:
    """Infiere la secuencia VERDE / AMARILLO / ROJO para UN acceso específico usando:
    1) Cruces efectivos de `linea_parada` en sentido del flujo (evidencia directa de VERDE).
    2) Velocidad de descarga en `zona_descarga` y avance en `zona_cola`.
    3) Vehículos detenidos junto a `linea_parada` sin cruces (evidencia de ROJO).
    4) Inserción de `AMARILLO` (`duracion_amarillo_estimada_seg`) solo en transiciones VERDE -> ROJO.
    """
    meta = track_data["clip_meta"]
    fps = float(meta["fps"])
    stride = max(1, int(meta.get("frame_stride", 1)))
    total_frames = max(1, int(meta["total_frames"]))

    v_stop = float(params.get("umbral_detencion_px_s", 16.0))
    v_green = float(params.get("velocidad_descarga_verde_px_s", 34.0))
    smooth_sec = float(params.get("ventana_suavizado_semaforo_seg", 2.5))
    yellow_sec = float(params.get("duracion_amarillo_estimada_seg", 3.0))
    max_stop_dist = float(params.get("distancia_max_cola_stop_px", 280.0))
    cross_win_frames = max(stride, int(round(float(params.get("ventana_cruce_verde_seg", 1.5)) * fps)))

    flow_dir = (float(approach["vector_flujo_esperado"][0]), float(approach["vector_flujo_esperado"][1]))
    discharge_poly = approach["zona_descarga"]
    queue_poly = approach["zona_cola"]
    stop_a = tuple(approach["linea_parada"][0])
    stop_b = tuple(approach["linea_parada"][1])

    by_frame: dict[int, list[dict[str, Any]]] = defaultdict(list)
    tracks: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for rec in track_data.get("records", []):
        fid = int(rec["frame_id"])
        by_frame[fid].append(rec)
        tracks[int(rec["track_id"])].append(rec)

    # 1) Señal directa de cruces efectivos por `linea_parada`
    crossing_frames: list[int] = []
    for obs_list in tracks.values():
        obs_list.sort(key=lambda r: int(r["frame_id"]))
        for k in range(1, len(obs_list)):
            p1 = tuple(obs_list[k - 1].get("punto_base") or obs_list[k - 1]["centroide"])
            p2 = tuple(obs_list[k].get("punto_base") or obs_list[k]["centroide"])
            alpha = segment_crossing_fraction(p1, p2, stop_a, stop_b, expected_direction=flow_dir)
            if alpha is not None:
                f1 = int(obs_list[k - 1]["frame_id"])
                f2 = int(obs_list[k]["frame_id"])
                crossing_frames.append(int(round(f1 + alpha * (f2 - f1))))
                break

    raw = np.full(total_frames, -1, dtype=np.int32)

    # 2) Clasificación binaria frame a frame (VERDE vs ROJO) desde flujo/cola
    for f_idx, obs in sorted(by_frame.items()):
        if f_idx >= total_frames or not obs:
            continue

        discharge_forward_speeds: list[float] = []
        queue_moving_speeds: list[float] = []
        stopped_near_stop = 0

        for rec in obs:
            pt = tuple(rec.get("punto_base") or rec["centroide"])
            speed = float(rec["velocidad_px_s"])
            vx = float(rec.get("vx_px_s", 0.0))
            vy = float(rec.get("vy_px_s", 0.0))
            forward_dot = vx * flow_dir[0] + vy * flow_dir[1]
            cos_align = forward_dot / max(speed, 1e-6) if speed > 1e-3 else 0.0

            if point_in_polygon(pt, queue_poly):
                dist_stop = distance_point_to_segment(pt, stop_a, stop_b)
                if dist_stop <= max_stop_dist:
                    if speed < v_stop:
                        stopped_near_stop += 1
                    elif forward_dot >= v_stop * 0.85 and cos_align >= 0.50:
                        queue_moving_speeds.append(speed)
            elif point_in_polygon(pt, discharge_poly):
                if forward_dot >= v_stop * 0.85 and cos_align >= 0.65:
                    discharge_forward_speeds.append(speed)

        state = -1
        if stopped_near_stop >= 1 and not queue_moving_speeds:
            state = STATE_RED
        elif discharge_forward_speeds and float(np.mean(discharge_forward_speeds)) >= v_green:
            state = STATE_GREEN
        elif queue_moving_speeds and float(np.mean(queue_moving_speeds)) >= v_green * 0.85 and stopped_near_stop == 0:
            state = STATE_GREEN

        if state >= 0:
            raw[f_idx : min(total_frames, f_idx + stride)] = state

    # 3) Los cruces reales de la línea de parada confirman estado VERDE en su vecindad inmediata
    for cf in crossing_frames:
        f0 = max(0, cf - cross_win_frames // 2)
        f1 = min(total_frames, cf + cross_win_frames // 2 + 1)
        raw[f0:f1] = STATE_GREEN

    default_state = STATE_GREEN if crossing_frames else STATE_RED
    filled = _fill_unknown_states(raw, default_state=default_state)
    smoothed = _smooth_states_median(filled, fps=fps, window_sec=smooth_sec)

    # 4) Insertar AMARILLO únicamente al cierre de una fase VERDE -> ROJO
    yellow_frames = max(1, int(round(yellow_sec * fps)))
    final_states = smoothed.copy()
    for i in range(1, total_frames):
        if smoothed[i - 1] == STATE_GREEN and smoothed[i] == STATE_RED:
            g_start = i - 1
            while g_start > 0 and smoothed[g_start - 1] == STATE_GREEN:
                g_start -= 1
            if (i - g_start) >= yellow_frames * 2:
                final_states[max(g_start, i - yellow_frames) : i] = STATE_YELLOW

    return final_states


def _hsv_conflicts_with_flow(hsv_states: np.ndarray, flow_states: np.ndarray) -> bool:
    if len(hsv_states) != len(flow_states) or len(hsv_states) == 0:
        return True
    agreement = float(np.mean(hsv_states == flow_states))
    flow_red_ratio = float(np.mean(flow_states == STATE_RED))
    hsv_red_ratio = float(np.mean(hsv_states == STATE_RED))
    if flow_red_ratio >= 0.20 and hsv_red_ratio < 0.03:
        return True
    return agreement < 0.45


def states_to_sequence(states: np.ndarray, fps: float) -> list[dict[str, Any]]:
    """Convierte el vector de estados en intervalos continuos en segundos reales."""
    if len(states) == 0:
        return []
    seq: list[dict[str, Any]] = []
    n = len(states)
    i = 0
    while i < n:
        j = i + 1
        while j < n and states[j] == states[i]:
            j += 1
        t0 = round(i / max(fps, 1e-6), 3)
        t1 = round(j / max(fps, 1e-6), 3)
        seq.append(
            {
                "estado": STATE_NAMES[int(states[i])],
                "frame_inicio": int(i),
                "frame_fin": int(j - 1),
                "inicio_seg": t0,
                "fin_seg": t1,
                "duracion_seg": round(t1 - t0, 3),
            }
        )
        i = j
    return seq


def state_at_time(sequence: list[dict[str, Any]], timestamp_sec: float) -> str:
    """Devuelve el estado ('VERDE', 'AMARILLO', 'ROJO') para un `timestamp_sec` exacto."""
    ts = float(timestamp_sec)
    for seg in sequence:
        if float(seg["inicio_seg"]) <= ts <= float(seg["fin_seg"]):
            return str(seg["estado"])
    return str(sequence[-1]["estado"]) if sequence else "VERDE"


def state_at_frame(sequence: list[dict[str, Any]], frame_id: int) -> str:
    for seg in sequence:
        if int(seg["frame_inicio"]) <= frame_id <= int(seg["frame_fin"]):
            return str(seg["estado"])
    return str(sequence[-1]["estado"]) if sequence else "VERDE"


def analyze_clip_traffic_lights(
    clip_entry: dict[str, Any],
    track_data: dict[str, Any],
    geometry: dict[str, Any],
    clips_dir: Path = CLIPS_DIR,
) -> dict[str, Any]:
    """Ejecuta el análisis semafórico por cada acceso de `config_geometria.json`."""
    meta = track_data["clip_meta"]
    fps = float(meta["fps"])
    total_frames = max(1, int(meta["total_frames"]))
    params = geometry["parametros_ingenieria"]
    smooth_sec = float(params.get("ventana_suavizado_semaforo_seg", 2.5))
    clip_path = clips_dir / clip_entry["filename"]

    approaches = iter_approaches(geometry)
    por_acceso: dict[str, Any] = {}

    for acc in approaches:
        aid = str(acc["id"])
        roi_cfg = acc.get("semaforo_roi") or {"modo": "flow"}
        mode = str(roi_cfg.get("modo", "flow")).lower()

        flow_states = infer_states_for_approach(track_data, acc, params)
        used_method = "flow_crossings"
        hsv_conf = 0.0
        chosen_states = flow_states

        if mode in ("hsv", "auto") and clip_path.exists():
            raw_hsv, hsv_conf = analyze_hsv_roi_video(
                clip_path=clip_path,
                roi=roi_cfg,
                total_frames=total_frames,
                video_fps=fps,
                sample_fps=LIGHT_SAMPLE_FPS,
            )
            hsv_smoothed = _smooth_states_median(
                _fill_unknown_states(raw_hsv, default_state=STATE_GREEN),
                fps=fps,
                window_sec=smooth_sec,
            )
            if mode == "hsv":
                chosen_states = hsv_smoothed
                used_method = "hsv"
            elif hsv_conf >= 0.55 and not _hsv_conflicts_with_flow(hsv_smoothed, flow_states):
                chosen_states = hsv_smoothed
                used_method = "hsv"

        green_sec = round(float(np.sum(chosen_states == STATE_GREEN)) / max(fps, 1e-6), 2)
        yellow_sec = round(float(np.sum(chosen_states == STATE_YELLOW)) / max(fps, 1e-6), 2)
        red_sec = round(float(np.sum(chosen_states == STATE_RED)) / max(fps, 1e-6), 2)

        por_acceso[aid] = {
            "luz_verde_seg": green_sec,
            "luz_amarilla_seg": yellow_sec,
            "luz_roja_seg": red_sec,
            "metodo_semaforo": used_method,
            "confianza_optica_hsv": hsv_conf,
            "secuencia_estados": states_to_sequence(chosen_states, fps=fps),
        }

    # Promedio consolidado para vistas globales + compatibilidad con consumidores de 1 secuencia
    primary_id = str(approaches[0]["id"])
    avg_g = round(float(np.mean([v["luz_verde_seg"] for v in por_acceso.values()])), 2)
    avg_y = round(float(np.mean([v["luz_amarilla_seg"] for v in por_acceso.values()])), 2)
    avg_r = round(float(np.mean([v["luz_roja_seg"] for v in por_acceso.values()])), 2)

    return {
        "luz_verde_seg": avg_g,
        "luz_amarilla_seg": avg_y,
        "luz_roja_seg": avg_r,
        "metodo_semaforo": por_acceso[primary_id]["metodo_semaforo"],
        "confianza_optica_hsv": por_acceso[primary_id]["confianza_optica_hsv"],
        "secuencia_estados": por_acceso[primary_id]["secuencia_estados"],
        "por_acceso": por_acceso,
    }


def run_phase3(
    clip_indices: set[int] | None = None,
    manifest_path: Path = MANIFEST_PATH,
    geometry_path: Path = GEOMETRY_CONFIG_PATH,
) -> dict[str, Any]:
    """Ejecuta la Fase 3 v3 sobre los clips cacheados."""
    t_phase = time.perf_counter()
    ensure_pipeline_dirs()
    geometry = read_json(geometry_path)
    entries = load_manifest(manifest_path, clip_indices=clip_indices)

    results_by_clip: dict[str, Any] = {}
    if phase_output_path(3).exists():
        try:
            results_by_clip = read_json(phase_output_path(3))
        except Exception:
            results_by_clip = {}

    for entry in entries:
        t0 = time.perf_counter()
        idx = int(entry["index"])
        tpath = track_cache_path(idx)
        if not tpath.exists():
            raise FileNotFoundError(
                f"Falta caché de Fase 1 para Clip #{idx:02d}: {tpath}. Ejecuta Fase 1 primero."
            )

        track_data = read_json(tpath)
        metrics = analyze_clip_traffic_lights(entry, track_data, geometry)
        results_by_clip[str(idx)] = metrics
        dt_clip = time.perf_counter() - t0

        resumen = " | ".join(
            f"{aid}: V={info['luz_verde_seg']:.1f}/A={info['luz_amarilla_seg']:.1f}/R={info['luz_roja_seg']:.1f}s"
            for aid, info in metrics["por_acceso"].items()
        )
        print(f"  [Fase 3] Clip #{idx:02d} ({entry['horario_completo']}) en {dt_clip:.2f}s -> {resumen}")

    atomic_write_json(phase_output_path(3), results_by_clip)
    print(f"[Fase 3 v3] Fase completada en {time.perf_counter() - t_phase:.2f}s.")
    return results_by_clip


def main() -> int:
    parser = argparse.ArgumentParser(description="Fase 3 v3: Tiempos por color de semáforo multi-acceso.")
    parser.parse_args()
    run_phase3()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
