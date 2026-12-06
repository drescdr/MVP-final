"""Fase 7 (v3) — Consolidación Multi-Acceso, Matriz O–D y Reportes (CSV + XLSX + JSON Calibración).

Genera en `resultados/`:
  1. `analisis_trafico_mut.csv` — Tabla consolidada UTF-8 (clips + resúmenes por bloque horario).
  2. `analisis_trafico_mut.xlsx` — Libro Excel formateado con 4 pestañas ejecutivas:
       - `Analisis_Trafico_MUT`: métricas globales + flujo por acceso + resúmenes con rojo pastel en bloque pico.
       - `Detalle_Por_Acceso`: desglose completo por cada acceso real (`apoquindo_in`, `tobalaba_in`, `nueva_providencia_in`).
       - `Matriz_OD_Virajes`: movimientos Origen → Destino (virajes reales) y flujos en las 5 salidas.
       - `Resumen_Bloques`: tabla compacta de Promedio, Mediana y Desv. Estándar por bloque horario.
  3. `flujos_mut_observados.json` — Resumen listo para alimentar calibración GEH en `visualizador.py`,
     rutas en `simulador_particulas.py` y workflows Vellum/SUMO.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import csv
from pathlib import Path
import time
from typing import Any

import numpy as np
from openpyxl import Workbook  # type: ignore[import-not-found]
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side  # type: ignore[import-not-found]
from openpyxl.utils import get_column_letter  # type: ignore[import-not-found]

from cv_pipeline.utils import (
    GEOMETRY_CONFIG_PATH,
    MANIFEST_PATH,
    OBSERVED_FLOWS_PATH,
    RESULTS_DIR,
    atomic_write_json,
    ensure_pipeline_dirs,
    iter_approaches,
    iter_exits,
    load_manifest,
    parse_horario_to_block,
    phase_output_path,
    read_json,
)

NON_RED_PASTEL_PALETTE: tuple[str, ...] = (
    "EAF2F8",
    "E9F7EF",
    "FEF9E7",
    "F5EEF8",
    "E8F8F5",
    "FDF2E9",
    "EBF5FB",
    "EAFAF1",
    "E8EAF6",
    "E0F7FA",
    "F4ECF7",
    "F1F8E9",
    "FFFDE7",
    "ECEFF1",
)

PEAK_BLOCK_CLIP_HEX = "FADBD8"
PEAK_BLOCK_SUMMARY_HEX = "F5B7B1"


def _build_columns_schema(
    approaches: list[dict[str, Any]],
    exits: list[dict[str, Any]],
) -> list[tuple[str, str, bool, str]]:
    """Define `(key, header_label, is_numeric, excel_num_format)` para la hoja principal."""
    cols: list[tuple[str, str, bool, str]] = [
        ("tipo_fila", "Tipo Fila", False, "@"),
        ("estadistico", "Estadístico", False, "@"),
        ("clip_index", "Clip #", False, "@"),
        ("filename", "Archivo", False, "@"),
        ("bloque_horario", "Bloque Horario", False, "@"),
        ("horario_completo", "Horario Completo", False, "@"),
        ("es_hora_punta", "Hora Punta (18-19h)", False, "@"),
        ("duracion_verificada_seg", "Duración Clip (s)", True, "0.00"),
        # Fase 1
        ("vehiculos_totales", "Vehículos Totales", True, "0.00"),
        ("autos", "Autos", True, "0.00"),
        ("buses", "Buses", True, "0.00"),
        ("camiones", "Camiones", True, "0.00"),
        ("motos", "Motos", True, "0.00"),
        # Fase 2 global
        ("cantidad_carriles", "Carriles Activos (Total)", True, "0.00"),
        ("pista_mas_popular", "Pista Más Popular", False, "@"),
    ]

    # Flujos, demanda y verde por cada acceso real
    for acc in approaches:
        aid = str(acc["id"])
        n_p = len(acc["carriles"])
        cols.append((f"{aid}_veh", f"{aid} ({n_p}p) Veh", True, "0.00"))
        cols.append((f"{aid}_flujo_h", f"{aid} Flujo (v/h)", True, "0.00"))
        cols.append((f"{aid}_demanda_h", f"{aid} Demanda (v/h)", True, "0.00"))
        cols.append((f"{aid}_verde_s", f"{aid} Verde (s)", True, "0.00"))

    # Flujos en las 5 salidas reales
    for ex in exits:
        eid = str(ex["id"])
        n_p = int(ex.get("carriles_calibrados", 1))
        cols.append((f"{eid}_flujo_h", f"Salida {eid} ({n_p}p) v/h", True, "0.00"))

    cols.extend(
        [
            # Consolidado Fases 3–6
            ("luz_verde_seg", "Luz Verde Prom. (s)", True, "0.00"),
            ("luz_amarilla_seg", "Luz Amarilla Prom. (s)", True, "0.00"),
            ("luz_roja_seg", "Luz Roja Prom. (s)", True, "0.00"),
            ("metodo_semaforo", "Método Semáforo", False, "@"),
            ("vehiculos_llegan_en_verde", "Llegadas en Verde (veh)", True, "0.00"),
            ("tiempo_detencion_promedio_seg", "Detención Prom. en Rojo (s)", True, "0.00"),
            ("flujo_veh_min", "Flujo Total (veh/min)", True, "0.00"),
            ("flujo_veh_hora", "Flujo Total (veh/h)", True, "0.00"),
            ("demanda_veh_min", "Demanda Total (veh/min)", True, "0.00"),
            ("demanda_veh_hora", "Demanda Total (veh/h)", True, "0.00"),
            ("flujo_saturacion_veh_h_verde", "Flujo Saturación (veh/h verde)", True, "0.00"),
            ("tiempo_verde_efectivo_seg", "Verde Efectivo Prom. (s)", True, "0.00"),
        ]
    )
    return cols


def consolidate_clip_rows(
    entries: list[dict[str, Any]],
    geometry: dict[str, Any],
    phases: dict[int, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Combina `manifest_clips.json` con Fases 1..6 generando:
    - `clip_rows`: filas consolidadas por clip
    - `approach_rows`: filas detalladas (clip × acceso)
    - `od_rows`: filas de movimientos O–D por clip
    """
    approaches = iter_approaches(geometry)
    exits = iter_exits(geometry)

    clip_rows: list[dict[str, Any]] = []
    approach_rows: list[dict[str, Any]] = []
    od_rows: list[dict[str, Any]] = []

    for entry in entries:
        idx = int(entry["index"])
        key = str(idx)
        if key not in phases[1]:
            continue

        p1 = phases[1][key]
        p2 = phases[2][key]
        p3 = phases[3][key]
        p4 = phases[4][key]
        p5 = phases[5][key]
        p6 = phases[6][key]

        tipos = p1.get("tipo_vehiculo", {})
        horario = str(entry["horario_completo"])
        bloque = parse_horario_to_block(horario)

        row: dict[str, Any] = {
            "tipo_fila": "CLIP",
            "estadistico": "Valor Clip",
            "clip_index": idx,
            "filename": entry["filename"],
            "bloque_horario": bloque,
            "horario_completo": horario,
            "es_hora_punta": "Sí" if entry.get("es_hora_punta") else "No",
            "duracion_verificada_seg": float(entry.get("duracion_verificada_seg") or 60.0),
            "vehiculos_totales": int(p1["vehiculos_totales"]),
            "autos": int(tipos.get("auto", 0)),
            "buses": int(tipos.get("bus", 0)),
            "camiones": int(tipos.get("camion", 0)),
            "motos": int(tipos.get("moto", 0)),
            "cantidad_carriles": int(p2["cantidad_carriles"]),
            "pista_mas_popular": str(p2.get("pista_mas_popular", "")),
            "luz_verde_seg": float(p3["luz_verde_seg"]),
            "luz_amarilla_seg": float(p3["luz_amarilla_seg"]),
            "luz_roja_seg": float(p3["luz_roja_seg"]),
            "metodo_semaforo": str(p3.get("metodo_semaforo", "")),
            "vehiculos_llegan_en_verde": int(p4["vehiculos_llegan_en_verde"]),
            "tiempo_detencion_promedio_seg": float(p4["tiempo_detencion_promedio_seg"]),
            "flujo_veh_min": float(p5["flujo_vehicular"]["veh_min"]),
            "flujo_veh_hora": float(p5["flujo_vehicular"]["veh_hora"]),
            "demanda_veh_min": float(p5["demanda"]["veh_min"]),
            "demanda_veh_hora": float(p5["demanda"]["veh_hora"]),
            "flujo_saturacion_veh_h_verde": p6.get("flujo_de_saturacion"),
            "tiempo_verde_efectivo_seg": float(p6["tiempo_verde_efectivo_seg"]),
        }

        p2_acc = p2.get("por_acceso") or {}
        p3_acc = p3.get("por_acceso") or {}
        p4_acc = p4.get("por_acceso") or {}
        p5_acc = p5.get("por_acceso") or {}
        p5_sal = p5.get("por_salida") or {}
        p6_acc = p6.get("por_acceso") or {}
        mat_od = p2.get("matriz_od") or {}

        for acc in approaches:
            aid = str(acc["id"])
            a2 = p2_acc.get(aid) or {}
            a3 = p3_acc.get(aid) or {}
            a4 = p4_acc.get(aid) or {}
            a5 = p5_acc.get(aid) or {}
            a6 = p6_acc.get(aid) or {}

            f_hr = float((a5.get("flujo_vehicular") or {}).get("veh_hora", 0.0))
            d_hr = float((a5.get("demanda") or {}).get("veh_hora", 0.0))
            v_seg = float(a3.get("luz_verde_seg", 0.0))
            row[f"{aid}_veh"] = int(a2.get("vehiculos_en_carriles", 0))
            row[f"{aid}_flujo_h"] = f_hr
            row[f"{aid}_demanda_h"] = d_hr
            row[f"{aid}_verde_s"] = v_seg

            approach_rows.append(
                {
                    "clip_index": idx,
                    "bloque_horario": bloque,
                    "horario_completo": horario,
                    "acceso_id": aid,
                    "acceso_nombre": str(acc.get("nombre", aid)),
                    "carriles_activos": int(a2.get("cantidad_carriles", 0)),
                    "carriles_calibrados": int(a2.get("carriles_calibrados", len(acc["carriles"]))),
                    "vehiculos_en_carriles": int(a2.get("vehiculos_en_carriles", 0)),
                    "pista_mas_popular": str(a2.get("pista_mas_popular", "Sin flujo")),
                    "luz_verde_seg": v_seg,
                    "luz_amarilla_seg": float(a3.get("luz_amarilla_seg", 0.0)),
                    "luz_roja_seg": float(a3.get("luz_roja_seg", 0.0)),
                    "llegadas_en_verde": int(a4.get("vehiculos_llegan_en_verde", 0)),
                    "detencion_prom_s": float(a4.get("tiempo_detencion_promedio_seg", 0.0)),
                    "descargados": int(a5.get("vehiculos_descargados", 0)),
                    "retenidos_cola": int(a5.get("vehiculos_retenidos_cola_final", 0)),
                    "flujo_veh_h": f_hr,
                    "demanda_veh_h": d_hr,
                    "flujo_saturacion": a6.get("flujo_de_saturacion"),
                    "verde_efectivo_s": float(a6.get("tiempo_verde_efectivo_seg", 0.0)),
                    "capacidad_veh_h": a6.get("capacidad_veh_h"),
                    "grado_saturacion_vc": a6.get("grado_saturacion_vc"),
                }
            )

            for eid, od_info in (mat_od.get(aid) or {}).items():
                od_rows.append(
                    {
                        "clip_index": idx,
                        "bloque_horario": bloque,
                        "horario_completo": horario,
                        "origen": aid,
                        "destino": eid,
                        "vehiculos": int(od_info.get("vehiculos", 0)),
                        "porcentaje_origen": float(od_info.get("porcentaje", 0.0)),
                    }
                )

        for ex in exits:
            eid = str(ex["id"])
            s5 = p5_sal.get(eid) or {}
            row[f"{eid}_flujo_h"] = float(s5.get("flujo_veh_hora", 0.0))

        clip_rows.append(row)

    return clip_rows, approach_rows, od_rows


def _calc_stat(values: list[float], stat_kind: str) -> float | None:
    if not values:
        return None
    arr = np.asarray(values, dtype=float)
    if stat_kind == "PROMEDIO":
        return round(float(np.mean(arr)), 2)
    if stat_kind == "MEDIANA":
        return round(float(np.median(arr)), 2)
    if stat_kind == "DESV_ESTANDAR":
        ddof = 1 if len(arr) >= 2 else 0
        return round(float(np.std(arr, ddof=ddof)), 2)
    raise ValueError(f"Estadístico desconocido: {stat_kind}")


def compute_block_statistics(
    clip_rows: list[dict[str, Any]],
    numeric_keys: list[str],
) -> tuple[list[dict[str, Any]], str, list[str]]:
    """Calcula Promedio, Mediana y Desv. Estándar por `bloque_horario` y global."""
    by_block: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in clip_rows:
        by_block[str(row["bloque_horario"])].append(row)

    ordered_blocks = sorted(by_block.keys(), key=lambda b: int(b.split(":")[0]))
    mean_flow_by_block: dict[str, tuple[float, float, float]] = {}
    for block in ordered_blocks:
        b_rows = by_block[block]
        mean_flow = float(np.mean([float(r["flujo_veh_hora"]) for r in b_rows]))
        mean_demand = float(np.mean([float(r["demanda_veh_hora"]) for r in b_rows]))
        mean_total = float(np.mean([float(r["vehiculos_totales"]) for r in b_rows]))
        mean_flow_by_block[block] = (mean_flow, mean_demand, mean_total)

    peak_block = max(ordered_blocks, key=lambda b: mean_flow_by_block[b])

    stat_defs = [
        ("PROMEDIO", "Promedio"),
        ("MEDIANA", "Mediana"),
        ("DESV_ESTANDAR", "Desv. Estándar"),
    ]

    summary_rows: list[dict[str, Any]] = []
    for block in ordered_blocks:
        b_rows = by_block[block]
        n_clips = len(b_rows)
        for stat_code, stat_label in stat_defs:
            srow: dict[str, Any] = {
                "tipo_fila": f"RESUMEN_{stat_code}",
                "estadistico": stat_label,
                "clip_index": f"N={n_clips}",
                "filename": f"Resumen {block}",
                "bloque_horario": block,
                "horario_completo": block,
                "es_hora_punta": "BLOQUE MAX FLUJO" if block == peak_block else "-",
                "pista_mas_popular": "-",
                "metodo_semaforo": "-",
            }
            for k in numeric_keys:
                vals = [float(r[k]) for r in b_rows if r.get(k) is not None]
                srow[k] = _calc_stat(vals, stat_code)
            summary_rows.append(srow)

    for stat_code, stat_label in stat_defs:
        grow: dict[str, Any] = {
            "tipo_fila": f"GLOBAL_{stat_code}",
            "estadistico": f"Global — {stat_label}",
            "clip_index": f"N={len(clip_rows)}",
            "filename": "Todos los clips",
            "bloque_horario": "GLOBAL",
            "horario_completo": "00:00-24:00",
            "es_hora_punta": "-",
            "pista_mas_popular": "-",
            "metodo_semaforo": "-",
        }
        for k in numeric_keys:
            vals = [float(r[k]) for r in clip_rows if r.get(k) is not None]
            grow[k] = _calc_stat(vals, stat_code)
        summary_rows.append(grow)

    return summary_rows, peak_block, ordered_blocks


def build_observed_flows_json(
    geometry: dict[str, Any],
    clip_rows: list[dict[str, Any]],
    approach_rows: list[dict[str, Any]],
    od_rows: list[dict[str, Any]],
    peak_block: str,
) -> dict[str, Any]:
    """Genera `flujos_mut_observados.json` listo para calibración GEH del simulador y Vellum/SUMO."""
    approaches = iter_approaches(geometry)
    exits = iter_exits(geometry)

    tot_autos = sum(int(r["autos"]) for r in clip_rows)
    tot_buses = sum(int(r["buses"]) for r in clip_rows)
    tot_cam = sum(int(r["camiones"]) for r in clip_rows)
    tot_motos = sum(int(r["motos"]) for r in clip_rows)
    tot_all = max(1, tot_autos + tot_buses + tot_cam + tot_motos)

    por_acceso: dict[str, Any] = {}
    aforos_simulador: dict[str, float] = {}

    for acc in approaches:
        aid = str(acc["id"])
        rows_a = [r for r in approach_rows if r["acceso_id"] == aid]
        rows_peak = [r for r in rows_a if r["bloque_horario"] == peak_block]
        mean_flujo = round(float(np.mean([r["flujo_veh_h"] for r in rows_a])), 1) if rows_a else 0.0
        mean_dem = round(float(np.mean([r["demanda_veh_h"] for r in rows_a])), 1) if rows_a else 0.0
        peak_flujo = round(float(np.mean([r["flujo_veh_h"] for r in rows_peak])), 1) if rows_peak else mean_flujo
        mean_g = round(float(np.mean([r["luz_verde_seg"] for r in rows_a])), 1) if rows_a else 0.0
        mean_y = round(float(np.mean([r["luz_amarilla_seg"] for r in rows_a])), 1) if rows_a else 0.0
        mean_r = round(float(np.mean([r["luz_roja_seg"] for r in rows_a])), 1) if rows_a else 0.0
        mean_delay = round(float(np.mean([r["detencion_prom_s"] for r in rows_a])), 2) if rows_a else 0.0

        por_acceso[aid] = {
            "nombre": str(acc.get("nombre", aid)),
            "carriles": len(acc["carriles"]),
            "simulador_tramo": acc.get("simulador_tramo"),
            "flujo_prom_veh_h": mean_flujo,
            "demanda_prom_veh_h": mean_dem,
            "flujo_bloque_pico_veh_h": peak_flujo,
            "verde_prom_s": mean_g,
            "amarillo_prom_s": mean_y,
            "rojo_prom_s": mean_r,
            "detencion_prom_s": mean_delay,
        }
        if acc.get("simulador_tramo"):
            aforos_simulador[str(acc["simulador_tramo"])] = mean_dem if mean_dem > 0 else mean_flujo

    # Matriz O–D acumulada (probabilidades reales de giro por origen)
    od_totals: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in od_rows:
        od_totals[str(r["origen"])][str(r["destino"])] += int(r["vehiculos"])

    matriz_od_prob: dict[str, dict[str, Any]] = {}
    for acc in approaches:
        aid = str(acc["id"])
        allowed = acc.get("movimientos_permitidos") or [str(ex["id"]) for ex in exits]
        tot_o = sum(od_totals[aid].get(eid, 0) for eid in allowed)
        matriz_od_prob[aid] = {}
        for eid in allowed:
            cnt = od_totals[aid].get(eid, 0)
            matriz_od_prob[aid][eid] = {
                "vehiculos_totales": cnt,
                "probabilidad": round(cnt / tot_o, 4) if tot_o > 0 else 0.0,
            }

    por_salida = {}
    for ex in exits:
        eid = str(ex["id"])
        vals = [float(r.get(f"{eid}_flujo_h", 0.0)) for r in clip_rows]
        por_salida[eid] = {
            "nombre": str(ex.get("nombre", eid)),
            "carriles": int(ex.get("carriles_calibrados", 1)),
            "flujo_prom_veh_h": round(float(np.mean(vals)), 1) if vals else 0.0,
        }

    return {
        "interseccion": geometry.get("nombre_interseccion"),
        "geometry_version": geometry.get("geometry_version", "v3_multi_acceso"),
        "clips_analizados": len(clip_rows),
        "bloque_pico": peak_block,
        "composicion_vehicular": {
            "auto": round(tot_autos / tot_all, 4),
            "bus": round(tot_buses / tot_all, 4),
            "camion": round(tot_cam / tot_all, 4),
            "moto": round(tot_motos / tot_all, 4),
        },
        "por_acceso": por_acceso,
        "por_salida": por_salida,
        "matriz_od": matriz_od_prob,
        "aforos": aforos_simulador,
    }


def assign_block_colors(ordered_blocks: list[str], peak_block: str) -> dict[str, str]:
    color_map: dict[str, str] = {}
    palette_idx = 0
    for block in ordered_blocks:
        if block == peak_block:
            color_map[block] = PEAK_BLOCK_CLIP_HEX
        else:
            color_map[block] = NON_RED_PASTEL_PALETTE[palette_idx % len(NON_RED_PASTEL_PALETTE)]
            palette_idx += 1
    color_map["GLOBAL"] = "EAECEE"
    return color_map


def export_csv(
    csv_path: Path,
    schema: list[tuple[str, str, bool, str]],
    clip_rows: list[dict[str, Any]],
    summary_rows: list[dict[str, Any]],
) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    keys = [col[0] for col in schema]
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(keys)
        for row in clip_rows:
            writer.writerow(["" if row.get(k) is None else row.get(k) for k in keys])
        for srow in summary_rows:
            writer.writerow(["" if srow.get(k) is None else srow.get(k) for k in keys])


def _auto_fit_columns(ws: Any, min_width: int = 12, max_width: int = 38) -> None:
    for col_idx, col_cells in enumerate(ws.columns, start=1):
        max_len = 0
        for cell in col_cells:
            val_str = "" if cell.value is None else str(cell.value)
            if len(val_str) > max_len:
                max_len = len(val_str)
        ws.column_dimensions[get_column_letter(col_idx)].width = min(max(max_len + 3, min_width), max_width)


def export_excel(
    xlsx_path: Path,
    schema: list[tuple[str, str, bool, str]],
    clip_rows: list[dict[str, Any]],
    summary_rows: list[dict[str, Any]],
    approach_rows: list[dict[str, Any]],
    od_rows: list[dict[str, Any]],
    ordered_blocks: list[str],
    peak_block: str,
) -> None:
    """Genera `analisis_trafico_mut.xlsx` con 4 hojas ejecutivas formateadas."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Analisis_Trafico_MUT"
    ws.freeze_panes = "A2"

    color_map = assign_block_colors(ordered_blocks, peak_block)
    thin_side = Side(style="thin", color="D5D8DC")
    medium_top = Side(style="medium", color="5D6D7E")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    section_top_border = Border(left=thin_side, right=thin_side, top=medium_top, bottom=thin_side)

    header_fill = PatternFill(fill_type="solid", start_color="1B365D", end_color="1B365D")
    banner_fill = PatternFill(fill_type="solid", start_color="2C3E50", end_color="2C3E50")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    regular_font = Font(name="Calibri", size=10, bold=False, color="1C2833")
    bold_font = Font(name="Calibri", size=10, bold=True, color="1C2833")
    peak_bold_font = Font(name="Calibri", size=10, bold=True, color="78281F")

    center_align = Alignment(horizontal="center", vertical="center")
    left_align = Alignment(horizontal="left", vertical="center")
    right_align = Alignment(horizontal="right", vertical="center")

    def style_header(sheet: Any, headers: list[str]) -> None:
        sheet.append(headers)
        sheet.row_dimensions[1].height = 28
        for c_idx in range(1, len(headers) + 1):
            c = sheet.cell(row=1, column=c_idx)
            c.fill = header_fill
            c.font = header_font
            c.alignment = center_align
            c.border = cell_border

    # --- Hoja 1: Analisis_Trafico_MUT ---
    style_header(ws, [col[1] for col in schema])
    integer_like = {
        "vehiculos_totales", "autos", "buses", "camiones", "motos",
        "cantidad_carriles", "vehiculos_llegan_en_verde",
    }

    current_row = 2
    for row_data in clip_rows:
        block = str(row_data["bloque_horario"])
        is_peak = block == peak_block
        row_fill = PatternFill(fill_type="solid", start_color=color_map[block], end_color=color_map[block])
        for col_idx, (key, _label, is_num, num_fmt) in enumerate(schema, start=1):
            val = row_data.get(key)
            cell = ws.cell(row=current_row, column=col_idx, value=val)
            cell.fill = row_fill
            cell.border = cell_border
            cell.font = peak_bold_font if (is_peak and key in ("bloque_horario", "flujo_veh_hora")) else regular_font
            if is_num and val is not None:
                cell.alignment = right_align
                cell.number_format = "0" if (key in integer_like or key.endswith("_veh")) else num_fmt
            elif key in ("clip_index", "bloque_horario", "horario_completo", "es_hora_punta", "tipo_fila"):
                cell.alignment = center_align
            else:
                cell.alignment = left_align
        ws.row_dimensions[current_row].height = 20
        current_row += 1

    current_row += 1
    ws.cell(
        row=current_row,
        column=1,
        value=(
            f"RESUMEN ESTADÍSTICO POR BLOQUE HORARIO — Bloque Máximo Flujo: {peak_block} (rojo pastel)"
        ),
    )
    ws.merge_cells(start_row=current_row, start_column=1, end_row=current_row, end_column=len(schema))
    for c_idx in range(1, len(schema) + 1):
        bc = ws.cell(row=current_row, column=c_idx)
        bc.fill = banner_fill
        bc.font = header_font
        bc.alignment = left_align
    ws.row_dimensions[current_row].height = 25
    current_row += 1

    prev_block: str | None = None
    for srow in summary_rows:
        block = str(srow["bloque_horario"])
        is_new_group = block != prev_block
        prev_block = block
        is_peak = block == peak_block
        fill_hex = PEAK_BLOCK_SUMMARY_HEX if is_peak else color_map.get(block, "EAECEE")
        s_fill = PatternFill(fill_type="solid", start_color=fill_hex, end_color=fill_hex)
        is_mean = str(srow["tipo_fila"]).endswith("PROMEDIO")

        for col_idx, (key, _label, is_num, num_fmt) in enumerate(schema, start=1):
            val = srow.get(key)
            cell = ws.cell(row=current_row, column=col_idx, value=val)
            cell.fill = s_fill
            cell.border = section_top_border if is_new_group else cell_border
            cell.font = (peak_bold_font if is_mean else bold_font) if is_peak else (bold_font if is_mean else regular_font)
            if is_num and val is not None:
                cell.alignment = right_align
                cell.number_format = num_fmt
            elif key in ("clip_index", "bloque_horario", "horario_completo", "es_hora_punta", "tipo_fila"):
                cell.alignment = center_align
            else:
                cell.alignment = left_align
        ws.row_dimensions[current_row].height = 20
        current_row += 1
    _auto_fit_columns(ws)

    # --- Hoja 2: Detalle_Por_Acceso ---
    ws_acc = wb.create_sheet(title="Detalle_Por_Acceso")
    ws_acc.freeze_panes = "A2"
    acc_cols = [
        ("clip_index", "Clip #"),
        ("bloque_horario", "Bloque"),
        ("horario_completo", "Horario"),
        ("acceso_id", "Acceso ID"),
        ("acceso_nombre", "Nombre Acceso"),
        ("carriles_activos", "Pistas Activas"),
        ("carriles_calibrados", "Pistas Reales"),
        ("vehiculos_en_carriles", "Vehículos"),
        ("pista_mas_popular", "Pista Popular"),
        ("luz_verde_seg", "Verde (s)"),
        ("luz_amarilla_seg", "Amarillo (s)"),
        ("luz_roja_seg", "Rojo (s)"),
        ("llegadas_en_verde", "Llegadas Verde"),
        ("detencion_prom_s", "Detención (s)"),
        ("descargados", "Descargados"),
        ("retenidos_cola", "Retenidos Cola"),
        ("flujo_veh_h", "Flujo (v/h)"),
        ("demanda_veh_h", "Demanda (v/h)"),
        ("flujo_saturacion", "Saturación (v/h-v)"),
        ("verde_efectivo_s", "Verde Ef. (s)"),
        ("capacidad_veh_h", "Capacidad (v/h)"),
        ("grado_saturacion_vc", "Grado Sat (v/c)"),
    ]
    style_header(ws_acc, [h for _, h in acc_cols])
    for r_i, arow in enumerate(approach_rows, start=2):
        blk = str(arow["bloque_horario"])
        r_fill = PatternFill(fill_type="solid", start_color=color_map.get(blk, "FFFFFF"), end_color=color_map.get(blk, "FFFFFF"))
        for c_i, (k, _) in enumerate(acc_cols, start=1):
            c = ws_acc.cell(row=r_i, column=c_i, value=arow.get(k))
            c.fill = r_fill
            c.border = cell_border
            c.font = regular_font
            c.alignment = right_align if isinstance(arow.get(k), (int, float)) else left_align
    _auto_fit_columns(ws_acc)

    # --- Hoja 3: Matriz_OD_Virajes ---
    ws_od = wb.create_sheet(title="Matriz_OD_Virajes")
    ws_od.freeze_panes = "A2"
    od_cols = [
        ("clip_index", "Clip #"),
        ("bloque_horario", "Bloque"),
        ("horario_completo", "Horario"),
        ("origen", "Acceso Origen"),
        ("destino", "Salida Destino"),
        ("vehiculos", "Vehículos"),
        ("porcentaje_origen", "% del Origen"),
    ]
    style_header(ws_od, [h for _, h in od_cols])
    for r_i, orow in enumerate(od_rows, start=2):
        blk = str(orow["bloque_horario"])
        r_fill = PatternFill(fill_type="solid", start_color=color_map.get(blk, "FFFFFF"), end_color=color_map.get(blk, "FFFFFF"))
        for c_i, (k, _) in enumerate(od_cols, start=1):
            c = ws_od.cell(row=r_i, column=c_i, value=orow.get(k))
            c.fill = r_fill
            c.border = cell_border
            c.font = regular_font
            c.alignment = right_align if isinstance(orow.get(k), (int, float)) else left_align
    _auto_fit_columns(ws_od)

    # --- Hoja 4: Resumen_Bloques ---
    ws_sum = wb.create_sheet(title="Resumen_Bloques")
    ws_sum.freeze_panes = "A2"
    sum_schema = [col for col in schema if col[0] not in ("filename", "horario_completo", "pista_mas_popular", "metodo_semaforo")]
    style_header(ws_sum, [col[1] for col in sum_schema])
    prev_b: str | None = None
    for r_idx, srow in enumerate(summary_rows, start=2):
        block = str(srow["bloque_horario"])
        is_new_group = block != prev_b
        prev_b = block
        is_peak = block == peak_block
        fill_hex = PEAK_BLOCK_SUMMARY_HEX if is_peak else color_map.get(block, "EAECEE")
        s_fill = PatternFill(fill_type="solid", start_color=fill_hex, end_color=fill_hex)
        is_mean = str(srow["tipo_fila"]).endswith("PROMEDIO")
        for c_idx, (key, _label, is_num, num_fmt) in enumerate(sum_schema, start=1):
            val = srow.get(key)
            c = ws_sum.cell(row=r_idx, column=c_idx, value=val)
            c.fill = s_fill
            c.border = section_top_border if is_new_group else cell_border
            c.font = peak_bold_font if (is_peak and is_mean) else (bold_font if is_mean else regular_font)
            if is_num and val is not None:
                c.alignment = right_align
                c.number_format = num_fmt
            else:
                c.alignment = center_align
        ws_sum.row_dimensions[r_idx].height = 20
    _auto_fit_columns(ws_sum)

    xlsx_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(xlsx_path))


def run_phase7(
    clip_indices: set[int] | None = None,
    manifest_path: Path = MANIFEST_PATH,
    geometry_path: Path = GEOMETRY_CONFIG_PATH,
    results_dir: Path = RESULTS_DIR,
) -> dict[str, Any]:
    """Ejecuta la Fase 7 v3 generando CSV, XLSX multi-hoja y `flujos_mut_observados.json`."""
    t_phase = time.perf_counter()
    ensure_pipeline_dirs()
    geometry = read_json(geometry_path)
    entries = load_manifest(manifest_path, clip_indices=clip_indices)

    phases: dict[int, dict[str, Any]] = {}
    for p_num in range(1, 7):
        p_file = phase_output_path(p_num)
        if not p_file.exists():
            raise FileNotFoundError(
                f"Falta resultado de Fase {p_num} ({p_file}). Ejecuta las Fases 1..6 primero."
            )
        phases[p_num] = read_json(p_file)

    clip_rows, approach_rows, od_rows = consolidate_clip_rows(entries, geometry, phases)
    if not clip_rows:
        raise RuntimeError("No hay clips consolidados para exportar en Fase 7.")

    approaches = iter_approaches(geometry)
    exits = iter_exits(geometry)
    schema = _build_columns_schema(approaches, exits)
    numeric_keys = [col[0] for col in schema if col[2]]
    summary_rows, peak_block, ordered_blocks = compute_block_statistics(clip_rows, numeric_keys)

    csv_path = results_dir / "analisis_trafico_mut.csv"
    xlsx_path = results_dir / "analisis_trafico_mut.xlsx"
    json_flows_path = results_dir / OBSERVED_FLOWS_PATH.name

    export_csv(csv_path, schema, clip_rows, summary_rows)
    export_excel(xlsx_path, schema, clip_rows, summary_rows, approach_rows, od_rows, ordered_blocks, peak_block)

    observed_flows = build_observed_flows_json(geometry, clip_rows, approach_rows, od_rows, peak_block)
    atomic_write_json(json_flows_path, observed_flows)

    print(f"[Fase 7 v3] Consolidados {len(clip_rows)} clips en {len(ordered_blocks)} bloques horarios.")
    print(f"[Fase 7 v3] Bloque con mayor flujo promedio: {peak_block} (rojo pastel #{PEAK_BLOCK_SUMMARY_HEX}).")
    print(f"[Fase 7 v3] CSV generado:       {csv_path}")
    print(f"[Fase 7 v3] Excel generado:     {xlsx_path}")
    print(f"[Fase 7 v3] JSON calibración:   {json_flows_path}")
    print(f"[Fase 7 v3] Fase completada en {time.perf_counter() - t_phase:.2f}s.")

    return {
        "clips_consolidados": len(clip_rows),
        "bloques_horarios": ordered_blocks,
        "bloque_mayor_flujo": peak_block,
        "csv_path": str(csv_path),
        "xlsx_path": str(xlsx_path),
        "observed_flows_path": str(json_flows_path),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fase 7 v3: Consolidación multi-acceso y exportación CSV/Excel/JSON."
    )
    parser.parse_args()
    run_phase7()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
