"""Utilidades compartidas v3: diagnóstico GPU/CPU, geometría multi-acceso 2D e I/O compacto."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

import cv2
import numpy as np

PIPELINE_VERSION: str = "v3"

# Rutas estándar del proyecto ancladas a la raíz del repositorio
PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent
CLIPS_DIR: Path = PROJECT_ROOT / "clips_mut"
MANIFEST_PATH: Path = PROJECT_ROOT / "manifest_clips.json"
GEOMETRY_CONFIG_PATH: Path = PROJECT_ROOT / "config_geometria.json"
CACHE_TRACKS_DIR: Path = PROJECT_ROOT / "cache_tracks"
PHASES_CACHE_DIR: Path = CACHE_TRACKS_DIR / "phases"
RESULTS_DIR: Path = PROJECT_ROOT / "resultados"
OBSERVED_FLOWS_PATH: Path = RESULTS_DIR / "flujos_mut_observados.json"


# =============================================================================
# DETECCIÓN EXPLÍCITA DE HARDWARE (CUDA FP32 LIMPIO / MPS / CPU)
# =============================================================================

def detect_compute_device(preferred: str = "auto") -> dict[str, Any]:
    """Detecta explícitamente GPU NVIDIA CUDA (en FP32 limpio para máxima compatibilidad
    y velocidad en GPUs GTX/RTX) y prohíbe caídas silenciosas si se pidió `--device cuda`.
    """
    pref = (preferred or "auto").strip().lower()

    try:
        import torch  # type: ignore[import-not-found]
    except ImportError as exc:
        if pref in ("cuda", "gpu", "0", "cuda:0"):
            raise RuntimeError(
                "Se solicitó GPU CUDA pero `torch` no está instalado en este entorno."
            ) from exc
        return {
            "device": "cpu",
            "device_str": "cpu",
            "backend": "CPU (torch no instalado)",
            "gpu_name": None,
        }

    cuda_ok = bool(torch.cuda.is_available())
    if pref in ("cuda", "gpu", "0", "cuda:0"):
        if not cuda_ok:
            raise RuntimeError(
                "Se solicitó `--device cuda`, pero `torch.cuda.is_available()` es False.\n"
                "Verifica haber instalado PyTorch con soporte CUDA:\n"
                "  pip install torch torchvision --index-url https://download.pytorch.org/whl/cu124"
            )
        torch.backends.cudnn.benchmark = True
        gpu_name = torch.cuda.get_device_name(0)
        return {
            "device": 0,
            "device_str": "cuda:0",
            "backend": "CUDA (FP32)",
            "gpu_name": gpu_name,
        }

    if pref == "auto" and cuda_ok:
        torch.backends.cudnn.benchmark = True
        gpu_name = torch.cuda.get_device_name(0)
        return {
            "device": 0,
            "device_str": "cuda:0",
            "backend": "CUDA (FP32)",
            "gpu_name": gpu_name,
        }

    mps_backend = getattr(torch.backends, "mps", None)
    if pref in ("mps", "auto") and mps_backend is not None and mps_backend.is_available():
        return {
            "device": "mps",
            "device_str": "mps",
            "backend": "Apple MPS (FP32)",
            "gpu_name": "Apple Silicon GPU",
        }

    return {
        "device": "cpu",
        "device_str": "cpu",
        "backend": "CPU (FP32)",
        "gpu_name": None,
    }


# =============================================================================
# I/O ATÓMICO (COMPACTO PARA CACHÉS PESADOS) Y CARGA DE MANIFIESTO
# =============================================================================

def ensure_pipeline_dirs() -> None:
    """Crea las carpetas requeridas por el pipeline si no existen."""
    CACHE_TRACKS_DIR.mkdir(parents=True, exist_ok=True)
    PHASES_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)


def atomic_write_json(path: Path, data: Any, compact: bool = False) -> None:
    """Escribe JSON de manera atómica. Si `compact=True`, usa `separators=(',', ':')` sin indent."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        if compact:
            json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
        else:
            json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def load_manifest(
    manifest_path: Path = MANIFEST_PATH,
    clip_indices: set[int] | None = None,
) -> list[dict[str, Any]]:
    """Carga y ordena los clips desde `manifest_clips.json`, filtrando opcionalmente por índices."""
    if not manifest_path.exists():
        raise FileNotFoundError(
            f"No se encontró el manifiesto de clips en: {manifest_path}"
        )
    entries: list[dict[str, Any]] = read_json(manifest_path)
    entries = sorted(entries, key=lambda item: int(item["index"]))
    if clip_indices:
        entries = [item for item in entries if int(item["index"]) in clip_indices]
    return entries


def track_cache_path(clip_index: int) -> Path:
    return CACHE_TRACKS_DIR / f"clip_{int(clip_index):02d}_tracks.json"


def phase_output_path(phase_num: int) -> Path:
    return PHASES_CACHE_DIR / f"phase{int(phase_num)}_metrics.json"


def parse_horario_to_block(horario_completo: str) -> str:
    """Convierte '18:15:28-18:16:28' en su bloque horario '18:00-19:00'."""
    start_part = horario_completo.split("-")[0].strip()
    hour = int(start_part.split(":")[0])
    next_hour = (hour + 1) % 24
    return f"{hour:02d}:00-{next_hour:02d}:00"


# =============================================================================
# ADAPTADORES MULTI-ACCESO (v3) CON RESPALDO PARA GEOMETRÍA LEGADA (v2)
# =============================================================================

def iter_approaches(geometry: dict[str, Any]) -> list[dict[str, Any]]:
    """Devuelve la lista normalizada de accesos entrantes definidos en `config_geometria.json`.
    Compatible con formato v3 (`accesos`) y con formato legado mono-acceso (v2).
    """
    if isinstance(geometry.get("accesos"), list) and geometry["accesos"]:
        return list(geometry["accesos"])

    # Respaldo legado mono-acceso
    return [
        {
            "id": "acceso_principal",
            "nombre": str(geometry.get("nombre_interseccion", "Acceso Principal")),
            "vector_flujo_esperado": list(geometry.get("vector_flujo_esperado", [-0.99, 0.14])),
            "carriles": list(geometry.get("carriles", [])),
            "linea_parada": list(geometry.get("linea_parada", [])),
            "linea_entrada_cola": list(geometry.get("linea_entrada_cola", [])),
            "zona_cola": list(geometry.get("zona_cola", [])),
            "zona_descarga": list(geometry.get("zona_descarga", [])),
            "semaforo_roi": dict(geometry.get("semaforo_roi", {"modo": "flow"})),
            "movimientos_permitidos": [],
        }
    ]


def iter_exits(geometry: dict[str, Any]) -> list[dict[str, Any]]:
    """Devuelve la lista de ejes de salida calibrados en `config_geometria.json`."""
    if isinstance(geometry.get("salidas"), list):
        return list(geometry["salidas"])
    return []


# =============================================================================
# GEOMETRÍA COMPUTACIONAL 2D (POLÍGONOS, CRUCE DE SEGMENTOS, DISTANCIAS)
# =============================================================================

Point2D = tuple[float, float]


def point_in_polygon(point: Point2D, polygon: list[list[float]] | np.ndarray) -> bool:
    """Evalúa si un punto (x, y) pertenece al polígono (incluyendo su borde)."""
    poly_np = np.asarray(polygon, dtype=np.float32).reshape((-1, 1, 2))
    dist = cv2.pointPolygonTest(poly_np, (float(point[0]), float(point[1])), False)
    return dist >= 0.0


def segment_crossing_fraction(
    p1: Point2D,
    p2: Point2D,
    seg_a: Point2D,
    seg_b: Point2D,
    expected_direction: Point2D | None = None,
) -> float | None:
    """Si el desplazamiento p1 -> p2 cruza el segmento [seg_a, seg_b], devuelve la
    fracción interpolada alpha en [0, 1] del instante de cruce; de lo contrario None.
    """
    dx = p2[0] - p1[0]
    dy = p2[1] - p1[1]
    if abs(dx) < 1e-6 and abs(dy) < 1e-6:
        return None

    if expected_direction is not None:
        dot = dx * expected_direction[0] + dy * expected_direction[1]
        if dot <= 0.0:
            return None

    sx = seg_b[0] - seg_a[0]
    sy = seg_b[1] - seg_a[1]
    denom = dx * sy - dy * sx
    if abs(denom) < 1e-9:
        return None

    qpx = seg_a[0] - p1[0]
    qpy = seg_a[1] - p1[1]
    alpha = (qpx * sy - qpy * sx) / denom
    beta = (qpx * dy - qpy * dx) / denom

    if 0.0 <= alpha <= 1.0 and -0.02 <= beta <= 1.02:
        return float(min(max(alpha, 0.0), 1.0))
    return None


def distance_point_to_segment(pt: Point2D, seg_a: Point2D, seg_b: Point2D) -> float:
    """Distancia euclidiana mínima desde `pt` al segmento `[seg_a, seg_b]`."""
    vx = seg_b[0] - seg_a[0]
    vy = seg_b[1] - seg_a[1]
    wx = pt[0] - seg_a[0]
    wy = pt[1] - seg_a[1]

    seg_len_sq = vx * vx + vy * vy
    if seg_len_sq <= 1e-9:
        return math.hypot(wx, wy)

    proj = min(max((wx * vx + wy * vy) / seg_len_sq, 0.0), 1.0)
    closest_x = seg_a[0] + proj * vx
    closest_y = seg_a[1] + proj * vy
    return math.hypot(pt[0] - closest_x, pt[1] - closest_y)
