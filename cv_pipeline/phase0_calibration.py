"""Fase 0 (v3) — Calibración geométrica multi-acceso real de la intersección MUT / Tobalaba.

Topología real observada en la cámara Ledrium (Tobalaba - MUT, 1920x1080):
  ACCESOS ENTRANTES (3 accesos, 8 pistas de entrada):
    1. `apoquindo_in` (3 pistas, flechas rojas):
         -> `encomenderos_out` (2 pistas), `tajamar_out` (3 pistas), `nueva_providencia_out` (4 pistas)
    2. `tobalaba_in` (2 pistas Norte, flechas verdes; Tobalaba tiene 3 pistas totales: 2 Norte + 1 Sur):
         -> `apoquindo_out` (3 pistas), `encomenderos_out` (2p), `tajamar_out` (3p), `nueva_providencia_out` (4p)
    3. `nueva_providencia_in` (3 pistas, flechas azules):
         -> `apoquindo_out` (3 pistas), `tobalaba_sur_out` (1 pista Sur)

  EJES DE SALIDA (5 salidas, 13 pistas de salida):
    1. `encomenderos_out` (2 pistas)
    2. `tajamar_out` (3 pistas)
    3. `nueva_providencia_out` (4 pistas)
    4. `apoquindo_out` (3 pistas)
    5. `tobalaba_sur_out` (1 pista Sur)

Permite:
  1. Generar/validar `config_geometria.json` v3 con los 3 accesos y 5 salidas reales.
  2. Abrir calibrador interactivo OpenCV (`--interactive`) por acceso.
  3. Renderizar `resultados/calibracion_preview.jpg` para verificación visual inmediata.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from cv_pipeline.utils import (
    CLIPS_DIR,
    GEOMETRY_CONFIG_PATH,
    MANIFEST_PATH,
    RESULTS_DIR,
    atomic_write_json,
    ensure_pipeline_dirs,
    iter_approaches,
    iter_exits,
    load_manifest,
    read_json,
)

GEOMETRY_VERSION: str = "v3_multi_acceso"


def default_mut_geometry(width: int = 1920, height: int = 1080) -> dict[str, Any]:
    """Configuración geométrica real calibrada sobre la vista 1920x1080 de la cámara
    Ledrium Tobalaba-MUT (3 accesos entrantes + 5 salidas + movimientos O-D reales).
    """
    sx = width / 1920.0
    sy = height / 1080.0

    def scale_pts(pts: list[list[int]]) -> list[list[int]]:
        return [[int(round(x * sx)), int(round(y * sy))] for x, y in pts]

    def scale_roi(x1: int, y1: int, x2: int, y2: int, modo: str = "flow", nota: str = "") -> dict[str, Any]:
        return {
            "x1": int(round(x1 * sx)),
            "y1": int(round(y1 * sy)),
            "x2": int(round(x2 * sx)),
            "y2": int(round(y2 * sy)),
            "modo": modo,
            "nota": nota,
        }

    accesos: list[dict[str, Any]] = [
        {
            "id": "apoquindo_in",
            "nombre": "Av. Apoquindo (Entrada Oriente — 3 pistas)",
            "simulador_tramo": "Apoquindo_in",
            "color_bgr": [40, 45, 235],
            "vector_flujo_esperado": [-0.45, 0.89],
            "carriles": [
                {
                    "id": "apoquindo_p1",
                    "nombre": "Apoquindo P1 (Der -> Encomenderos)",
                    "poligono": scale_pts([[1218, 400], [1246, 400], [1285, 595], [1235, 588]]),
                },
                {
                    "id": "apoquindo_p2",
                    "nombre": "Apoquindo P2 (Centro -> Tajamar)",
                    "poligono": scale_pts([[1246, 400], [1274, 400], [1330, 602], [1285, 595]]),
                },
                {
                    "id": "apoquindo_p3",
                    "nombre": "Apoquindo P3 (Izq -> N. Providencia)",
                    "poligono": scale_pts([[1274, 400], [1304, 400], [1376, 610], [1330, 602]]),
                },
            ],
            "linea_entrada_cola": scale_pts([[1218, 400], [1304, 400]]),
            "linea_parada": scale_pts([[1235, 588], [1376, 610]]),
            "zona_cola": scale_pts([[1218, 400], [1304, 400], [1376, 610], [1235, 588]]),
            "zona_descarga": scale_pts([[1235, 588], [1376, 610], [1295, 705], [1120, 655]]),
            "semaforo_roi": scale_roi(
                1428, 636, 1448, 678,
                modo="flow",
                nota="Cabezales de Apoquindo miran en contra de cámara; inferencia por descarga y cola.",
            ),
            "movimientos_permitidos": [
                "encomenderos_out",
                "tajamar_out",
                "nueva_providencia_out",
            ],
        },
        {
            "id": "tobalaba_in",
            "nombre": "Av. Tobalaba (Entrada Sur->Norte — 2 pistas Norte)",
            "simulador_tramo": "Tobalaba_S_in",
            "color_bgr": [40, 205, 45],
            "vector_flujo_esperado": [-0.97, 0.24],
            "carriles": [
                {
                    "id": "tobalaba_in_p1",
                    "nombre": "Tobalaba Norte P1 (Der -> Apoquindo/Encom.)",
                    "poligono": scale_pts([[1852, 582], [1876, 616], [1660, 670], [1642, 638]]),
                },
                {
                    "id": "tobalaba_in_p2",
                    "nombre": "Tobalaba Norte P2 (Izq -> Tajamar/N. Prov.)",
                    "poligono": scale_pts([[1876, 616], [1900, 650], [1678, 702], [1660, 670]]),
                },
            ],
            "linea_entrada_cola": scale_pts([[1852, 582], [1900, 650]]),
            "linea_parada": scale_pts([[1642, 638], [1678, 702]]),
            "zona_cola": scale_pts([[1852, 582], [1900, 650], [1678, 702], [1642, 638]]),
            "zona_descarga": scale_pts([[1642, 638], [1678, 702], [1485, 735], [1465, 665]]),
            "semaforo_roi": scale_roi(
                1515, 622, 1534, 658,
                modo="flow",
                nota="Inferencia por cruces en línea de parada y descarga hacia eje poniente/oriente.",
            ),
            "movimientos_permitidos": [
                "apoquindo_out",
                "encomenderos_out",
                "tajamar_out",
                "nueva_providencia_out",
            ],
        },
        {
            "id": "nueva_providencia_in",
            "nombre": "Av. Nueva Providencia (Entrada SO->NE — 3 pistas)",
            "simulador_tramo": "Providencia_in",
            "color_bgr": [235, 160, 30],
            "vector_flujo_esperado": [-0.35, -0.94],
            "carriles": [
                {
                    "id": "nprov_in_p1",
                    "nombre": "N. Providencia In P1 (Izq -> Apoquindo)",
                    "poligono": scale_pts([[1742, 868], [1798, 838], [1675, 728], [1622, 750]]),
                },
                {
                    "id": "nprov_in_p2",
                    "nombre": "N. Providencia In P2 (Centro -> Apoquindo)",
                    "poligono": scale_pts([[1798, 838], [1856, 808], [1728, 706], [1675, 728]]),
                },
                {
                    "id": "nprov_in_p3",
                    "nombre": "N. Providencia In P3 (Der -> Tobalaba Sur)",
                    "poligono": scale_pts([[1856, 808], [1912, 778], [1782, 684], [1728, 706]]),
                },
            ],
            "linea_entrada_cola": scale_pts([[1742, 868], [1912, 778]]),
            "linea_parada": scale_pts([[1622, 750], [1782, 684]]),
            "zona_cola": scale_pts([[1742, 868], [1912, 778], [1782, 684], [1622, 750]]),
            "zona_descarga": scale_pts([[1622, 750], [1782, 684], [1710, 622], [1518, 668]]),
            "semaforo_roi": scale_roi(
                1762, 732, 1782, 768,
                modo="flow",
                nota="Acceso SO->NE hacia Apoquindo Oriente y giro derecha a Tobalaba 1 pista Sur.",
            ),
            "movimientos_permitidos": [
                "apoquindo_out",
                "tobalaba_sur_out",
            ],
        },
    ]

    salidas: list[dict[str, Any]] = [
        {
            "id": "encomenderos_out",
            "nombre": "Encomenderos (Salida Poniente — 2 pistas)",
            "simulador_tramo": "Vitacura_out",
            "carriles_calibrados": 2,
            "color_bgr": [220, 75, 220],
            "vector_flujo_esperado": [-0.99, -0.08],
            "linea_salida": scale_pts([[695, 592], [706, 655]]),
            "zona_salida": scale_pts([[510, 582], [730, 592], [740, 660], [510, 652]]),
        },
        {
            "id": "tajamar_out",
            "nombre": "Tajamar (Salida Poniente — 3 pistas)",
            "simulador_tramo": "Tajamar_out",
            "carriles_calibrados": 3,
            "color_bgr": [55, 215, 130],
            "vector_flujo_esperado": [-0.95, 0.30],
            "linea_salida": scale_pts([[692, 672], [728, 762]]),
            "zona_salida": scale_pts([[535, 695], [705, 668], [742, 764], [555, 798]]),
        },
        {
            "id": "nueva_providencia_out",
            "nombre": "Av. Nueva Providencia (Salida Poniente — 4 pistas)",
            "simulador_tramo": "Providencia_out",
            "carriles_calibrados": 4,
            "color_bgr": [255, 205, 55],
            "vector_flujo_esperado": [-0.88, 0.47],
            "linea_salida": scale_pts([[952, 772], [1088, 932]]),
            "zona_salida": scale_pts([[690, 882], [978, 762], [1120, 922], [830, 1065]]),
        },
        {
            "id": "apoquindo_out",
            "nombre": "Av. Apoquindo (Salida Oriente — 3 pistas)",
            "simulador_tramo": "Apoquindo_out",
            "carriles_calibrados": 3,
            "color_bgr": [165, 165, 255],
            "vector_flujo_esperado": [-0.55, -0.84],
            "linea_salida": scale_pts([[1462, 602], [1578, 576]]),
            "zona_salida": scale_pts([[1428, 492], [1522, 480], [1595, 584], [1462, 610]]),
        },
        {
            "id": "tobalaba_sur_out",
            "nombre": "Av. Tobalaba (Salida Sur — 1 pista Sur)",
            "simulador_tramo": "Tobalaba_S_out",
            "carriles_calibrados": 1,
            "color_bgr": [20, 215, 255],
            "vector_flujo_esperado": [0.78, -0.62],
            "linea_salida": scale_pts([[1812, 626], [1860, 686]]),
            "zona_salida": scale_pts([[1792, 622], [1916, 592], [1916, 674], [1838, 698]]),
        },
    ]

    # Lista plana de carriles entrantes (compatibilidad con lectores simples)
    flat_lanes = [lane for acc in accesos for lane in acc["carriles"]]

    return {
        "geometry_version": GEOMETRY_VERSION,
        "nombre_interseccion": "Nudo Tobalaba / Av. Apoquindo / Av. Nueva Providencia — Cámara MUT",
        "resolucion_referencia": {"width": width, "height": height},
        "accesos": accesos,
        "salidas": salidas,
        "carriles": flat_lanes,
        "parametros_ingenieria": {
            "umbral_detencion_px_s": 16.0,
            "velocidad_descarga_verde_px_s": 34.0,
            "ventana_suavizado_semaforo_seg": 2.5,
            "duracion_amarillo_estimada_seg": 3.0,
            "vehiculos_descartados_arranque": 2,
            "perdida_arranque_seg": 2.0,
            "perdida_despeje_seg": 1.5,
            "headway_saturacion_min_seg": 0.65,
            "headway_saturacion_max_seg": 4.5,
            "distancia_max_cola_stop_px": 280.0,
            "ventana_cruce_verde_seg": 1.5,
        },
    }


def extract_daytime_reference_frame(
    manifest_path: Path = MANIFEST_PATH,
    clips_dir: Path = CLIPS_DIR,
    reference_image: Path | None = None,
) -> tuple[np.ndarray, str]:
    """Extrae el primer frame válido de un clip diurno, o carga `reference_image` si se provee."""
    if reference_image is not None and reference_image.exists():
        img = cv2.imread(str(reference_image))
        if img is not None:
            if img.shape[1] != 1920 or img.shape[0] != 1080:
                img = cv2.resize(img, (1920, 1080), interpolation=cv2.INTER_CUBIC)
            return img, reference_image.name

    entries = load_manifest(manifest_path)
    if not entries:
        raise RuntimeError("El manifiesto no contiene clips para extraer el frame de referencia.")

    selected = entries[0]
    for item in entries:
        hour = int(str(item["horario_completo"]).split(":")[0])
        if 9 <= hour <= 16:
            selected = item
            break

    clip_path = clips_dir / selected["filename"]
    if clip_path.exists():
        cap = cv2.VideoCapture(str(clip_path))
        ok, frame = cap.read()
        cap.release()
        if ok and frame is not None:
            return frame, selected["filename"]

    # Respaldo si todavía no se descargan los mp4 pero ya existe preview previa
    fallback_img = RESULTS_DIR / "calibracion_preview.jpg"
    if fallback_img.exists():
        img = cv2.imread(str(fallback_img))
        if img is not None:
            return img, fallback_img.name

    raise RuntimeError(
        f"No se encontró el clip de referencia ({clip_path}). "
        "Copia `clips_mut/` o pasa `--reference-image <ruta.jpg>`."
    )


def render_calibration_preview(
    frame: np.ndarray,
    config: dict[str, Any],
    output_path: Path,
) -> None:
    """Dibuja los 3 accesos entrantes (con carriles, líneas de parada/entrada, zonas de descarga
    y vectores de flujo) y las 5 salidas con sus líneas de conteo O-D.
    """
    canvas = frame.copy()
    overlay = frame.copy()

    approaches = iter_approaches(config)
    exits = iter_exits(config)

    # 1) Rellenos semitransparentes
    for acc in approaches:
        color = tuple(int(c) for c in acc.get("color_bgr", [255, 190, 60]))
        for lane in acc.get("carriles", []):
            pts = np.array(lane["poligono"], dtype=np.int32)
            cv2.fillPoly(overlay, [pts], color)
        if acc.get("zona_descarga"):
            d_pts = np.array(acc["zona_descarga"], dtype=np.int32)
            cv2.fillPoly(overlay, [d_pts], (120, 240, 120))

    for ex in exits:
        color = tuple(int(c) for c in ex.get("color_bgr", [200, 200, 200]))
        if ex.get("zona_salida"):
            pts = np.array(ex["zona_salida"], dtype=np.int32)
            cv2.fillPoly(overlay, [pts], color)

    cv2.addWeighted(overlay, 0.28, canvas, 0.72, 0, canvas)

    # 2) Contornos, etiquetas y líneas de accesos
    for acc in approaches:
        color = tuple(int(c) for c in acc.get("color_bgr", [255, 190, 60]))
        lanes = acc.get("carriles", [])
        for idx, lane in enumerate(lanes, start=1):
            pts = np.array(lane["poligono"], dtype=np.int32)
            cv2.polylines(canvas, [pts], isClosed=True, color=color, thickness=2)
            c = pts.mean(axis=0).astype(int)
            cv2.putText(
                canvas,
                f"P{idx}",
                (int(c[0]) - 10, int(c[1]) + 5),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.50,
                (255, 255, 255),
                2,
                cv2.LINE_AA,
            )

        if acc.get("zona_descarga"):
            d_pts = np.array(acc["zona_descarga"], dtype=np.int32)
            cv2.polylines(canvas, [d_pts], isClosed=True, color=(80, 240, 80), thickness=1)

        if len(acc.get("linea_entrada_cola", [])) == 2:
            ea, eb = acc["linea_entrada_cola"]
            cv2.line(canvas, tuple(ea), tuple(eb), (255, 255, 0), 3, cv2.LINE_AA)

        if len(acc.get("linea_parada", [])) == 2:
            sa, sb = acc["linea_parada"]
            cv2.line(canvas, tuple(sa), tuple(sb), (30, 30, 255), 4, cv2.LINE_AA)
            mid = ((sa[0] + sb[0]) // 2, (sa[1] + sb[1]) // 2)
            vec = acc.get("vector_flujo_esperado", [0.0, 1.0])
            tip = (int(mid[0] + vec[0] * 48), int(mid[1] + vec[1] * 48))
            cv2.arrowedLine(canvas, mid, tip, (255, 255, 255), 2, cv2.LINE_AA, tipLength=0.35)

            lbl = f"{acc['id']} ({len(lanes)}p)"
            cv2.putText(
                canvas,
                lbl,
                (mid[0] - 65, mid[1] - 12),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (255, 255, 255),
                2,
                cv2.LINE_AA,
            )

    # 3) Contornos, compuertas de salida y etiquetas
    for ex in exits:
        color = tuple(int(c) for c in ex.get("color_bgr", [220, 220, 220]))
        if ex.get("zona_salida"):
            pts = np.array(ex["zona_salida"], dtype=np.int32)
            cv2.polylines(canvas, [pts], isClosed=True, color=color, thickness=2)
            c = pts.mean(axis=0).astype(int)
            lbl = f"{ex['id']} ({ex.get('carriles_calibrados', 1)}p)"
            cv2.putText(
                canvas,
                lbl,
                (int(c[0]) - 78, int(c[1]) + 4),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.52,
                (255, 255, 255),
                2,
                cv2.LINE_AA,
            )
        if len(ex.get("linea_salida", [])) == 2:
            ga, gb = ex["linea_salida"]
            cv2.line(canvas, tuple(ga), tuple(gb), (255, 255, 255), 3, cv2.LINE_AA)

    # Leyenda superior compacta
    cv2.rectangle(canvas, (12, 12), (820, 48), (15, 20, 30), -1)
    cv2.putText(
        canvas,
        "CALIBRACION v3 MULTI-ACCESO MUT | Rojo=Apoquindo(3p) | Verde=Tobalaba(2pN) | Azul=N.Providencia(3p) | Blanco=Salidas(5)",
        (22, 35),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.48,
        (240, 245, 255),
        1,
        cv2.LINE_AA,
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(output_path), canvas)


def _interactive_collect_shape(
    base_frame: np.ndarray,
    window_name: str,
    prompt_title: str,
    min_points: int,
    max_points: int | None = None,
    closed: bool = True,
) -> list[list[int]] | None:
    """Subrutina GUI OpenCV para capturar un polígono o segmento con el mouse."""
    pts: list[list[int]] = []

    def on_mouse(event: int, x: int, y: int, _flags: int, _param: Any) -> None:
        if event == cv2.EVENT_LBUTTONDOWN:
            if max_points is None or len(pts) < max_points:
                pts.append([int(x), int(y)])
        elif event == cv2.EVENT_RBUTTONDOWN and pts:
            pts.pop()

    cv2.setMouseCallback(window_name, on_mouse)

    while True:
        vis = base_frame.copy()
        cv2.rectangle(vis, (0, 0), (vis.shape[1], 68), (20, 20, 20), -1)
        cv2.putText(
            vis,
            prompt_title,
            (18, 28),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.64,
            (0, 230, 255),
            2,
            cv2.LINE_AA,
        )
        cv2.putText(
            vis,
            "Click Izq: punto | Click Der/Backspace: borrar | Enter: confirmar | F (sin pts): terminar carriles | Esc: cancelar",
            (18, 55),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.48,
            (220, 220, 220),
            1,
            cv2.LINE_AA,
        )

        for pt in pts:
            cv2.circle(vis, tuple(pt), 5, (0, 255, 255), -1)
        if len(pts) >= 2:
            arr = np.array(pts, dtype=np.int32)
            cv2.polylines(vis, [arr], isClosed=(closed and len(pts) >= 3), color=(0, 255, 120), thickness=2)

        cv2.imshow(window_name, vis)
        key = cv2.waitKey(25) & 0xFF

        if key in (27, ord("q")):
            return None
        if key == 8 and pts:
            pts.pop()
        if key in (ord("f"), ord("F")) and len(pts) == 0:
            return []
        if key in (13, 10) and len(pts) >= min_points:
            return pts


def run_interactive_calibration(
    frame: np.ndarray,
    base_config: dict[str, Any],
) -> dict[str, Any]:
    """Permite recalibrar interactivamente las líneas y carriles de cada acceso v3."""
    window_name = "Calibracion Geometrica Multi-Acceso MUT (OpenCV)"
    cv2.namedWindow(window_name, cv2.WINDOW_NORMAL)
    cv2.resizeWindow(window_name, 1440, 810)

    updated = dict(base_config)
    accesos_out: list[dict[str, Any]] = []
    working = frame.copy()

    try:
        for acc in iter_approaches(base_config):
            acc_id = acc["id"]
            lanes: list[dict[str, Any]] = []
            while True:
                idx = len(lanes) + 1
                poly = _interactive_collect_shape(
                    working,
                    window_name,
                    f"[{acc_id}] Carril #{idx} (>=3 pts, Enter guarda, 'F' sin puntos avanza)",
                    min_points=3,
                    closed=True,
                )
                if poly is None:
                    raise KeyboardInterrupt("Calibración cancelada por el usuario.")
                if len(poly) == 0:
                    if not lanes:
                        continue
                    break
                lanes.append({"id": f"{acc_id}_p{idx}", "nombre": f"{acc_id} P{idx}", "poligono": poly})
                cv2.polylines(working, [np.array(poly, dtype=np.int32)], True, (255, 200, 60), 2)

            stop_line = _interactive_collect_shape(
                working, window_name, f"[{acc_id}] 2 puntos para LINEA DE PARADA", min_points=2, max_points=2, closed=False
            )
            if not stop_line:
                raise KeyboardInterrupt("Cancelado en línea de parada.")
            entry_line = _interactive_collect_shape(
                working, window_name, f"[{acc_id}] 2 puntos para LINEA DE ENTRADA COLA", min_points=2, max_points=2, closed=False
            )
            if not entry_line:
                raise KeyboardInterrupt("Cancelado en línea de entrada.")
            discharge_poly = _interactive_collect_shape(
                working, window_name, f"[{acc_id}] Poligono ZONA DE DESCARGA (>=3 pts)", min_points=3, closed=True
            )
            if not discharge_poly:
                raise KeyboardInterrupt("Cancelado en zona de descarga.")

            entry_mid = np.mean(np.array(entry_line, dtype=float), axis=0)
            stop_mid = np.mean(np.array(stop_line, dtype=float), axis=0)
            flow_vec = stop_mid - entry_mid
            norm = float(np.linalg.norm(flow_vec)) or 1.0
            new_acc = dict(acc)
            new_acc.update(
                {
                    "carriles": lanes,
                    "linea_parada": stop_line,
                    "linea_entrada_cola": entry_line,
                    "zona_cola": [entry_line[0], entry_line[1], stop_line[1], stop_line[0]],
                    "zona_descarga": discharge_poly,
                    "vector_flujo_esperado": [round(float(flow_vec[0] / norm), 4), round(float(flow_vec[1] / norm), 4)],
                }
            )
            accesos_out.append(new_acc)
    finally:
        cv2.destroyAllWindows()

    updated["geometry_version"] = GEOMETRY_VERSION
    updated["resolucion_referencia"] = {"width": int(frame.shape[1]), "height": int(frame.shape[0])}
    updated["accesos"] = accesos_out
    updated["carriles"] = [lane for acc in accesos_out for lane in acc["carriles"]]
    return updated


def validate_geometry_config(config: dict[str, Any]) -> None:
    """Verifica que `config_geometria.json` tenga accesos/carriles/líneas válidos."""
    if "parametros_ingenieria" not in config:
        raise ValueError("Falta la clave obligatoria 'parametros_ingenieria' en config_geometria.json.")

    approaches = iter_approaches(config)
    if not approaches:
        raise ValueError("`config_geometria.json` debe definir al menos 1 acceso.")

    for acc in approaches:
        aid = acc.get("id", "sin_id")
        if not acc.get("carriles"):
            raise ValueError(f"El acceso '{aid}' debe definir al menos 1 carril.")
        if len(acc.get("linea_parada", [])) != 2 or len(acc.get("linea_entrada_cola", [])) != 2:
            raise ValueError(f"El acceso '{aid}' debe definir `linea_parada` y `linea_entrada_cola` con 2 puntos.")
        if len(acc.get("zona_cola", [])) < 3 or len(acc.get("zona_descarga", [])) < 3:
            raise ValueError(f"El acceso '{aid}' debe definir `zona_cola` y `zona_descarga` con >=3 puntos.")


def run_phase0(
    interactive: bool = False,
    reset_default: bool = False,
    config_path: Path = GEOMETRY_CONFIG_PATH,
    reference_image: Path | None = None,
) -> dict[str, Any]:
    """Ejecuta la Fase 0 v3: carga o actualiza `config_geometria.json` y genera vista previa."""
    ensure_pipeline_dirs()
    frame, ref_name = extract_daytime_reference_frame(reference_image=reference_image)
    height, width = frame.shape[:2]

    needs_upgrade = False
    if config_path.exists() and not reset_default:
        config = read_json(config_path)
        if config.get("geometry_version") != GEOMETRY_VERSION:
            needs_upgrade = True
            print(
                f"[Fase 0 v3] Detectada geometría previa ({config.get('geometry_version', 'v2_legada')}) "
                "-> actualizando automáticamente a topología real multi-acceso v3..."
            )
    else:
        needs_upgrade = True

    if needs_upgrade:
        config = default_mut_geometry(width=width, height=height)
        atomic_write_json(config_path, config)
        print(f"[Fase 0 v3] Guardado `config_geometria.json` v3 sobre {ref_name} ({width}x{height}).")

    if interactive:
        print(f"[Fase 0 v3] Abriendo calibrador interactivo OpenCV sobre {ref_name}...")
        config = run_interactive_calibration(frame, config)
        atomic_write_json(config_path, config)
        print(f"[Fase 0 v3] Guardada calibración interactiva en: {config_path}")

    validate_geometry_config(config)

    preview_path = RESULTS_DIR / "calibracion_preview.jpg"
    render_calibration_preview(frame, config, preview_path)

    n_acc = len(iter_approaches(config))
    n_lanes = sum(len(a["carriles"]) for a in iter_approaches(config))
    n_exits = len(iter_exits(config))
    print(
        f"[Fase 0 v3] Geometría lista: {n_acc} accesos ({n_lanes} carriles entrada), "
        f"{n_exits} salidas. Vista previa: {preview_path}"
    )
    return config


def main() -> int:
    parser = argparse.ArgumentParser(description="Fase 0 v3: Calibración geométrica multi-acceso MUT.")
    parser.add_argument("--interactive", action="store_true", help="Abre interfaz OpenCV por acceso.")
    parser.add_argument("--reset-default", action="store_true", help="Restaura geometría v3 por defecto.")
    parser.add_argument("--reference-image", type=Path, default=None, help="Imagen de referencia opcional.")
    args = parser.parse_args()
    run_phase0(
        interactive=args.interactive,
        reset_default=args.reset_default,
        reference_image=args.reference_image,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
