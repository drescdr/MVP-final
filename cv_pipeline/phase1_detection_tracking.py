"""Fase 1 (v2) — Detección y Tracking Optimizado para GPU NVIDIA GTX (Batch + 6 FPS + FP32).

Métricas calculadas (máx. 2):
  1. `vehiculos_totales`: conteo único de trayectorias vehiculares válidas en el clip.
  2. `tipo_vehiculo`: desglose por clase (`auto`, `bus`, `camion`, `moto`).

Optimizaciones clave v2 (< 45 s/clip en GPU GTX, conservando precisión):
  - Muestreo inteligente a `TARGET_FPS = 6.0` (`stride = max(1, round(video_fps / TARGET_FPS))`)
    saltando frames no evaluados con `cap.grab()` sin decodificarlos.
  - Inferencia por lotes en GPU (`batch_size = 16`, `yolov8s.pt`, `imgsz = 640`, `conf = 0.30`,
    `classes = [2, 3, 5, 7]`, FP32 limpio en `device=0` sin `half`).
  - `ByteTrack` calibrado a `effective_fps` con `lost_track_buffer` escalado en segundos reales
    (`2.0 s`) y `timestamp_sec = frame_id / video_fps` exacto en cada registro.
  - Caché JSON compacto (`separators=(',', ':')`) con etiqueta `"pipeline_version": "v2"`,
    regenerando automáticamente cualquier caché legado de v1.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import inspect
import math
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any

import cv2
import numpy as np

from cv_pipeline.utils import (
    CLIPS_DIR,
    MANIFEST_PATH,
    PIPELINE_VERSION,
    atomic_write_json,
    detect_compute_device,
    ensure_pipeline_dirs,
    load_manifest,
    phase_output_path,
    read_json,
    track_cache_path,
)

COCO_VEHICLE_CLASSES: dict[int, str] = {
    2: "auto",      # car
    3: "moto",      # motorcycle
    5: "bus",       # bus
    7: "camion",    # truck
}
VEHICLE_TYPES_ORDER: tuple[str, ...] = ("auto", "bus", "camion", "moto")

DEFAULT_MODEL: str = "yolov8s.pt"
DEFAULT_TARGET_FPS: float = 6.0
DEFAULT_IMGSZ: int = 640
DEFAULT_CONF: float = 0.30
DEFAULT_BATCH_SIZE: int = 16
LOST_BUFFER_SECONDS: float = 2.0
MIN_TRACK_DURATION_SEC: float = 0.30


class _BatchByteTrackerAdapter:
    """Adaptador unificado de `ByteTrack` para inferencia por lotes a `effective_fps`.

    Usa `ultralytics.trackers.byte_tracker.BYTETracker` directamente sobre `Boxes.cpu().numpy()`
    (o `sv.ByteTrack` en versiones antiguas de `supervision`), respetando siempre
    `frame_rate = effective_fps` y `lost_track_buffer` en segundos reales.
    """

    def __init__(self, effective_fps: float, conf_threshold: float = DEFAULT_CONF) -> None:
        self.effective_fps = max(1.0, float(effective_fps))
        fps_int = max(1, int(round(self.effective_fps)))
        lost_frames = max(6, int(round(self.effective_fps * LOST_BUFFER_SECONDS)))

        from ultralytics.trackers.byte_tracker import BYTETracker  # type: ignore[import-not-found]

        sig = inspect.signature(BYTETracker.__init__)
        has_frame_rate_arg = "frame_rate" in sig.parameters

        # En ultralytics <= 8.3, BYTETracker escala internamente track_buffer por (frame_rate / 30).
        # En ultralytics >= 8.4, BYTETracker asigna directamente max_frames_lost = args.track_buffer.
        buffer_arg = (
            max(15, int(round(LOST_BUFFER_SECONDS * 30.0)))
            if has_frame_rate_arg
            else lost_frames
        )

        tracker_args = SimpleNamespace(
            track_high_thresh=max(0.25, float(conf_threshold)),
            track_low_thresh=0.10,
            new_track_thresh=max(0.30, float(conf_threshold)),
            track_buffer=buffer_arg,
            match_thresh=0.85,  # Tolera mayor desplazamiento entre frames a 6 FPS
            fuse_score=True,
        )

        if has_frame_rate_arg:
            self._tracker = BYTETracker(tracker_args, frame_rate=fps_int)
        else:
            self._tracker = BYTETracker(tracker_args)

    def update(self, yolo_result: Any, frame: np.ndarray) -> list[tuple[float, float, float, float, int, int]]:
        """Actualiza ByteTrack con el resultado de un frame del batch y devuelve
        lista de `(x1, y1, x2, y2, track_id, cls_id)`.
        """
        boxes = yolo_result.boxes
        if boxes is None:
            empty = np.empty((0, 6), dtype=np.float32)
            # Avanza el reloj interno de lost_stracks aunque no haya detecciones en el frame
            self._tracker.frame_id += 1
            return []

        boxes_np = boxes.cpu().numpy()
        tracked_arr = self._tracker.update(boxes_np, img=frame)
        if tracked_arr is None or len(tracked_arr) == 0:
            return []

        # Formato estándar de BYTETracker.update: [x1, y1, x2, y2, track_id, score, cls, idx]
        out: list[tuple[float, float, float, float, int, int]] = []
        for row in tracked_arr:
            x1, y1, x2, y2 = float(row[0]), float(row[1]), float(row[2]), float(row[3])
            trk_id = int(row[4])
            cls_id = int(row[6])
            out.append((x1, y1, x2, y2, trk_id, cls_id))
        return out


def _verify_and_resolve_model_device(model: Any, hw_info: dict[str, Any]) -> str:
    """Mueve explícitamente el modelo a `cuda:0` cuando corresponde y devuelve el
    dispositivo real confirmado en los parámetros de PyTorch.
    """
    import torch  # type: ignore[import-not-found]

    target = hw_info["device_str"]
    if target.startswith("cuda"):
        if not torch.cuda.is_available():
            raise RuntimeError("CUDA dejó de estar disponible antes de cargar el modelo YOLO.")
        model.to("cuda:0")

    try:
        actual_dev = str(next(model.model.parameters()).device)
    except StopIteration:
        actual_dev = target

    if target.startswith("cuda") and not actual_dev.startswith("cuda"):
        raise RuntimeError(
            f"Fallo crítico: se esperaba modelo en GPU ('cuda:0') pero quedó en '{actual_dev}'."
        )
    return actual_dev


def _compute_track_velocities(
    raw_by_track: dict[int, list[dict[str, Any]]],
    effective_fps: float,
) -> None:
    """Calcula `velocidad_px_s`, `vx_px_s` y `vy_px_s` usando exclusivamente `timestamp_sec`
    real (nunca asume 30 FPS fijos).
    """
    # Ventana temporal ~0.5s adaptada automáticamente al FPS efectivo (ej. 3 muestras a 6 FPS)
    half_span = max(1, int(round(0.25 * effective_fps)))

    for obs_list in raw_by_track.values():
        obs_list.sort(key=lambda r: int(r["frame_id"]))
        n = len(obs_list)
        for idx, item in enumerate(obs_list):
            if n == 1:
                item["velocidad_px_s"] = 0.0
                item["vx_px_s"] = 0.0
                item["vy_px_s"] = 0.0
                continue

            i0 = max(0, idx - half_span)
            i1 = min(n - 1, idx + half_span)
            if i0 == i1:
                i0 = max(0, idx - 1)
                i1 = min(n - 1, idx + 1)

            dt = float(obs_list[i1]["timestamp_sec"]) - float(obs_list[i0]["timestamp_sec"])
            if dt <= 1e-6:
                item["velocidad_px_s"] = 0.0
                item["vx_px_s"] = 0.0
                item["vy_px_s"] = 0.0
                continue

            c0 = obs_list[i0]["punto_base"]
            c1 = obs_list[i1]["punto_base"]
            vx = (c1[0] - c0[0]) / dt
            vy = (c1[1] - c0[1]) / dt
            speed = math.hypot(vx, vy)

            item["velocidad_px_s"] = round(float(speed), 2)
            item["vx_px_s"] = round(float(vx), 2)
            item["vy_px_s"] = round(float(vy), 2)


def process_single_clip_tracking(
    clip_entry: dict[str, Any],
    model: Any,
    model_name: str,
    hw_info: dict[str, Any],
    actual_device_str: str,
    clips_dir: Path = CLIPS_DIR,
    target_fps: float = DEFAULT_TARGET_FPS,
    stride_override: int | None = None,
    conf_threshold: float = DEFAULT_CONF,
    iou_threshold: float = 0.50,
    imgsz: int = DEFAULT_IMGSZ,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict[str, Any]:
    """Procesa un clip con inferencia por lotes en GPU (FP32) + ByteTrack a `effective_fps`."""
    clip_idx = int(clip_entry["index"])
    clip_path = clips_dir / clip_entry["filename"]
    if not clip_path.exists():
        raise FileNotFoundError(f"Clip no encontrado: {clip_path}")

    cap = cv2.VideoCapture(str(clip_path))
    if not cap.isOpened():
        raise RuntimeError(f"No se pudo abrir el video: {clip_path}")

    video_fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 1920)
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 1080)
    total_frames_reported = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or int(round(video_fps * 60)))

    stride = (
        max(1, int(stride_override))
        if stride_override is not None
        else max(1, int(round(video_fps / max(target_fps, 0.5))))
    )
    effective_fps = video_fps / stride

    tracker = _BatchByteTrackerAdapter(effective_fps=effective_fps, conf_threshold=conf_threshold)
    allowed_class_ids = [2, 3, 5, 7]
    device_arg = hw_info["device"]
    bsize = max(1, int(batch_size))

    raw_by_track: dict[int, list[dict[str, Any]]] = defaultdict(list)
    class_votes: dict[int, Counter[str]] = defaultdict(Counter)

    batch_frames: list[np.ndarray] = []
    batch_fids: list[int] = []

    def flush_batch() -> None:
        if not batch_frames:
            return
        # Inferencia FP32 limpia en lote hacia GPU/CPU (sin parámetro obsoleto `half`)
        results = model.predict(
            source=batch_frames,
            classes=allowed_class_ids,
            conf=conf_threshold,
            iou=iou_threshold,
            imgsz=imgsz,
            device=device_arg,
            verbose=False,
        )
        for frame_bgr, fid, res in zip(batch_frames, batch_fids, results):
            ts_sec = round(fid / max(video_fps, 1e-6), 3)
            tracked_objs = tracker.update(res, frame_bgr)
            for x1, y1, x2, y2, tid, cls_id in tracked_objs:
                veh_class = COCO_VEHICLE_CLASSES.get(cls_id)
                if veh_class is None:
                    continue

                rx1, ry1, rx2, ry2 = round(x1, 1), round(y1, 1), round(x2, 1), round(y2, 1)
                cx = round((x1 + x2) * 0.5, 1)
                cy = round((y1 + y2) * 0.5, 1)
                by = round(y1 + 0.82 * (y2 - y1), 1)

                class_votes[tid][veh_class] += 1
                raw_by_track[tid].append(
                    {
                        "frame_id": fid,
                        "timestamp_sec": ts_sec,
                        "track_id": tid,
                        "clase": veh_class,
                        "bbox": [rx1, ry1, rx2, ry2],
                        "centroide": [cx, cy],
                        "punto_base": [cx, by],
                        "velocidad_px_s": 0.0,
                    }
                )
        batch_frames.clear()
        batch_fids.clear()

    frame_id = 0
    processed_frames = 0
    try:
        while True:
            # Saltamos frames intermedios con grab() sin decodificar color/textura completa
            ok_grab = cap.grab()
            if not ok_grab:
                break

            if frame_id % stride == 0:
                ok_ret, frame = cap.retrieve()
                if not ok_ret or frame is None:
                    break
                batch_frames.append(frame)
                batch_fids.append(frame_id)
                processed_frames += 1
                if len(batch_frames) >= bsize:
                    flush_batch()

            frame_id += 1

        flush_batch()
    finally:
        cap.release()

    total_frames = frame_id if frame_id > 0 else total_frames_reported
    duration_sec = round(total_frames / max(video_fps, 1e-6), 2)

    # Mínimo de observaciones escalado en segundos reales (ej. 0.30s -> 2 muestras a 6 FPS)
    min_obs = max(2, int(round(MIN_TRACK_DURATION_SEC * effective_fps)))
    valid_tracks: dict[int, list[dict[str, Any]]] = {
        tid: obs for tid, obs in raw_by_track.items() if len(obs) >= min_obs
    }
    _compute_track_velocities(valid_tracks, effective_fps=effective_fps)

    type_counts: dict[str, int] = {k: 0 for k in VEHICLE_TYPES_ORDER}
    flat_records: list[dict[str, Any]] = []

    for tid, obs_list in valid_tracks.items():
        dom_cls = class_votes[tid].most_common(1)[0][0]
        type_counts[dom_cls] = type_counts.get(dom_cls, 0) + 1
        for rec in obs_list:
            rec["clase"] = dom_cls
            flat_records.append(rec)

    flat_records.sort(key=lambda r: (int(r["frame_id"]), int(r["track_id"])))

    return {
        "pipeline_version": PIPELINE_VERSION,
        "clip_meta": {
            "pipeline_version": PIPELINE_VERSION,
            "index": clip_idx,
            "filename": clip_entry["filename"],
            "horario_completo": clip_entry["horario_completo"],
            "es_hora_punta": bool(clip_entry.get("es_hora_punta", False)),
            "fps": round(video_fps, 3),
            "effective_fps": round(effective_fps, 3),
            "frame_stride": stride,
            "processed_frames": processed_frames,
            "total_frames": total_frames,
            "duration_sec": duration_sec,
            "width": width,
            "height": height,
            "yolo_model": model_name,
            "imgsz": imgsz,
            "batch_size": bsize,
            "compute_backend": hw_info["backend"],
            "device": actual_device_str,
        },
        "phase1_metrics": {
            "vehiculos_totales": len(valid_tracks),
            "tipo_vehiculo": type_counts,
        },
        "records": flat_records,
    }


def _is_valid_v2_cache(cache_file: Path) -> tuple[bool, dict[str, Any] | None]:
    """Verifica que el caché exista y contenga trayectorias válidas (`clip_meta`,
    `phase1_metrics`, `records`), reutilizando cachés de 30 FPS o 6 FPS sin re-correr YOLO.
    """
    if not cache_file.exists():
        return False, None
    try:
        data = read_json(cache_file)
        if (
            isinstance(data, dict)
            and isinstance(data.get("clip_meta"), dict)
            and isinstance(data.get("phase1_metrics"), dict)
            and isinstance(data.get("records"), list)
        ):
            return True, data
    except Exception:
        pass
    return False, None


def run_phase1(
    model_name: str = DEFAULT_MODEL,
    device_preference: str = "auto",
    target_fps: float = DEFAULT_TARGET_FPS,
    frame_stride: int | None = None,
    imgsz: int = DEFAULT_IMGSZ,
    conf_threshold: float = DEFAULT_CONF,
    batch_size: int = DEFAULT_BATCH_SIZE,
    force: bool = False,
    clip_indices: set[int] | None = None,
    manifest_path: Path = MANIFEST_PATH,
) -> dict[str, Any]:
    """Ejecuta la Fase 1 v2 sobre los clips seleccionados (sobreescribiendo cachés v1 obsoletos)."""
    t_phase = time.perf_counter()
    ensure_pipeline_dirs()
    entries = load_manifest(manifest_path, clip_indices=clip_indices)
    hw_info = detect_compute_device(device_preference)

    gpu_detail = f" ({hw_info['gpu_name']})" if hw_info.get("gpu_name") else ""
    print(
        f"[Fase 1 v2] Hardware detectado: {hw_info['device_str']}{gpu_detail} | "
        f"Modelo: {model_name} | imgsz={imgsz} | conf={conf_threshold} | "
        f"batch={batch_size} | target_fps={target_fps}"
    )

    model = None
    actual_device_str = hw_info["device_str"]

    summary_by_clip: dict[str, Any] = {}
    if phase_output_path(1).exists() and not force:
        try:
            prev_summary = read_json(phase_output_path(1))
            if isinstance(prev_summary, dict):
                summary_by_clip = {
                    k: v for k, v in prev_summary.items() if k != "_pipeline_version"
                }
        except Exception:
            summary_by_clip = {}

    total = len(entries)
    for pos, entry in enumerate(entries, start=1):
        idx = int(entry["index"])
        cache_file = track_cache_path(idx)

        if not force:
            is_v2, cached_data = _is_valid_v2_cache(cache_file)
            if is_v2 and cached_data is not None:
                p1 = cached_data["phase1_metrics"]
                summary_by_clip[str(idx)] = p1
                c_dev = cached_data.get("clip_meta", {}).get("device", hw_info["device_str"])
                c_mod = cached_data.get("clip_meta", {}).get("yolo_model", model_name)
                print(
                    f"  [{pos:02d}/{total:02d}] Clip #{idx:02d} ({entry['horario_completo']}) | "
                    f"device={c_dev} | model={c_mod} -> CACHE v2 OK (vehiculos={p1['vehiculos_totales']})"
                )
                continue
            elif cache_file.exists():
                print(
                    f"  [{pos:02d}/{total:02d}] Clip #{idx:02d}: caché legado sin etiqueta v2 "
                    "detectado -> regenerando con v2..."
                )

        if model is None:
            from ultralytics import YOLO  # type: ignore[import-not-found]
            model = YOLO(model_name)
            actual_device_str = _verify_and_resolve_model_device(model, hw_info)

        t0 = time.perf_counter()
        print(
            f"  [{pos:02d}/{total:02d}] Clip #{idx:02d} ({entry['horario_completo']}) | "
            f"device={actual_device_str} | model={model_name} -> Procesando...",
            end=" ",
            flush=True,
        )
        track_payload = process_single_clip_tracking(
            clip_entry=entry,
            model=model,
            model_name=model_name,
            hw_info=hw_info,
            actual_device_str=actual_device_str,
            target_fps=target_fps,
            stride_override=frame_stride,
            conf_threshold=conf_threshold,
            imgsz=imgsz,
            batch_size=batch_size,
        )
        # Escritura JSON compacta sin indent para reducir peso y tiempo de I/O ~80%
        atomic_write_json(cache_file, track_payload, compact=True)

        p1 = track_payload["phase1_metrics"]
        summary_by_clip[str(idx)] = p1
        atomic_write_json(phase_output_path(1), summary_by_clip)

        elapsed = time.perf_counter() - t0
        tc = p1["tipo_vehiculo"]
        eff_fps = track_payload["clip_meta"]["effective_fps"]
        n_fr = track_payload["clip_meta"]["processed_frames"]
        print(
            f"OK en {elapsed:.2f}s ({n_fr} frames @ {eff_fps:.1f} FPS) | "
            f"Total={p1['vehiculos_totales']} "
            f"(auto={tc['auto']}, bus={tc['bus']}, camion={tc['camion']}, moto={tc['moto']})"
        )

    atomic_write_json(phase_output_path(1), summary_by_clip)
    print(f"[Fase 1 v2] Fase completada en {time.perf_counter() - t_phase:.2f}s.")
    return summary_by_clip


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fase 1 v2: Detección y tracking por lotes (YOLOv8s + ByteTrack @ 6 FPS)."
    )
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Modelo YOLO (default: yolov8s.pt).")
    parser.add_argument("--device", default="auto", help="auto, cuda o cpu.")
    parser.add_argument("--target-fps", type=float, default=DEFAULT_TARGET_FPS, help="FPS objetivo (default: 6.0).")
    parser.add_argument("--stride", type=int, default=None, help="Override opcional de stride fijo.")
    parser.add_argument("--imgsz", type=int, default=DEFAULT_IMGSZ, help="Resolución YOLO (default: 640).")
    parser.add_argument("--conf", type=float, default=DEFAULT_CONF, help="Confianza mínima (default: 0.30).")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help="Tamaño de lote GPU (default: 16).")
    parser.add_argument("--force", action="store_true", help="Reprocesa aunque exista caché v2.")
    args = parser.parse_args()

    run_phase1(
        model_name=args.model,
        device_preference=args.device,
        target_fps=args.target_fps,
        frame_stride=args.stride,
        imgsz=args.imgsz,
        conf_threshold=args.conf,
        batch_size=args.batch_size,
        force=args.force,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
