"""Fase 2 (v3) — Asignación Multi-Acceso de Carriles, Salidas y Matriz Origen–Destino (Virajes).

Para cada vehículo rastreado (`track_id`):
  1. Identifica su **acceso entrante** (`apoquindo_in`, `tobalaba_in`, `nueva_providencia_in`)
     y su **carril dominante** dentro de ese acceso, validando alineación con el
     `vector_flujo_esperado` para evitar contaminación de flujos en sentido contrario.
  2. Identifica su **eje de salida** (`encomenderos_out`, `tajamar_out`, `nueva_providencia_out`,
     `apoquindo_out`, `tobalaba_sur_out`) por cruce de `linea_salida` o permanencia en `zona_salida`.
  3. Construye la **matriz de movimientos O–D (virajes reales)** y la **popularidad por pista**
     tanto por acceso como consolidada.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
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


def _direction_compatible(
    obs: dict[str, Any],
    flow_vec: tuple[float, float],
    min_speed: float = 10.0,
) -> bool:
    """Si el vehículo está en movimiento, exige que su desplazamiento no vaya en sentido opuesto."""
    speed = float(obs.get("velocidad_px_s", 0.0))
    if speed < min_speed:
        return True  # Vehículo detenido en cola: siempre compatible con la pista
    vx = float(obs.get("vx_px_s", 0.0))
    vy = float(obs.get("vy_px_s", 0.0))
    dot = vx * flow_vec[0] + vy * flow_vec[1]
    return dot >= -0.20 * speed


def assign_dominant_lanes_for_clip(
    track_data: dict[str, Any],
    geometry_config: dict[str, Any],
) -> dict[str, Any]:
    """Asigna cada `track_id` a su acceso entrante, carril dominante y eje de salida O–D."""
    approaches = iter_approaches(geometry_config)
    exits = iter_exits(geometry_config)

    # Agrupar observaciones ordenadas por tiempo por track_id
    tracks: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for rec in track_data.get("records", []):
        tracks[int(rec["track_id"])].append(rec)
    for obs_list in tracks.values():
        obs_list.sort(key=lambda r: float(r["timestamp_sec"]))

    track_to_approach: dict[str, str] = {}
    track_to_lane: dict[str, str] = {}
    track_to_exit: dict[str, str] = {}

    lane_counts: dict[str, int] = {}
    lane_names: dict[str, str] = {}
    approach_lane_ids: dict[str, list[str]] = {}
    approach_names: dict[str, str] = {}
    allowed_exits_by_acc: dict[str, set[str]] = {}

    for acc in approaches:
        aid = str(acc["id"])
        approach_names[aid] = str(acc.get("nombre", aid))
        lids: list[str] = []
        for lane in acc["carriles"]:
            lid = str(lane["id"])
            lids.append(lid)
            lane_counts[lid] = 0
            lane_names[lid] = str(lane["nombre"])
        approach_lane_ids[aid] = lids
        allowed_exits_by_acc[aid] = set(str(x) for x in acc.get("movimientos_permitidos", []))

    exit_counts: dict[str, int] = {str(ex["id"]): 0 for ex in exits}
    od_counts: dict[str, dict[str, int]] = {
        str(acc["id"]): {str(ex["id"]): 0 for ex in exits}
        for acc in approaches
    }

    for tid, obs_list in tracks.items():
        if not obs_list:
            continue

        # 1) Votación de acceso + carril entrante (filtrada por dirección del flujo)
        lane_votes: Counter[tuple[str, str]] = Counter()
        approach_first_ts: dict[str, float] = {}

        for obs in obs_list:
            pt_base = tuple(obs.get("punto_base") or obs["centroide"])
            pt_cent = tuple(obs["centroide"])
            ts = float(obs["timestamp_sec"])

            matched_pair: tuple[str, str] | None = None
            for acc in approaches:
                aid = str(acc["id"])
                fvec = (float(acc["vector_flujo_esperado"][0]), float(acc["vector_flujo_esperado"][1]))
                if not _direction_compatible(obs, fvec):
                    continue
                for lane in acc["carriles"]:
                    if point_in_polygon(pt_base, lane["poligono"]) or point_in_polygon(pt_cent, lane["poligono"]):
                        matched_pair = (aid, str(lane["id"]))
                        break
                if matched_pair is not None:
                    break

            if matched_pair is not None:
                lane_votes[matched_pair] += 1
                aid_m = matched_pair[0]
                if aid_m not in approach_first_ts:
                    approach_first_ts[aid_m] = ts

        # Respaldo: si no cayó en polígono pero cruzó la línea de parada o entrada del acceso
        best_approach: str | None = None
        best_lane: str | None = None
        if lane_votes:
            (best_approach, best_lane), _ = lane_votes.most_common(1)[0]
        else:
            for acc in approaches:
                aid = str(acc["id"])
                fvec = (float(acc["vector_flujo_esperado"][0]), float(acc["vector_flujo_esperado"][1]))
                stop_a, stop_b = tuple(acc["linea_parada"][0]), tuple(acc["linea_parada"][1])
                for k in range(1, len(obs_list)):
                    p1 = tuple(obs_list[k - 1].get("punto_base") or obs_list[k - 1]["centroide"])
                    p2 = tuple(obs_list[k].get("punto_base") or obs_list[k]["centroide"])
                    if segment_crossing_fraction(p1, p2, stop_a, stop_b, expected_direction=fvec) is not None:
                        best_approach = aid
                        # Carril más cercano a p2
                        best_lane = str(acc["carriles"][0]["id"])
                        approach_first_ts[aid] = float(obs_list[k]["timestamp_sec"])
                        break
                if best_approach is not None:
                    break

        if best_approach is not None and best_lane is not None:
            track_to_approach[str(tid)] = best_approach
            track_to_lane[str(tid)] = best_lane
            lane_counts[best_lane] = lane_counts.get(best_lane, 0) + 1

        # 2) Detección del eje de salida (cruce de linea_salida o permanencia en zona_salida)
        min_exit_ts = approach_first_ts.get(best_approach, -1.0) if best_approach else -1.0
        best_exit: str | None = None
        best_exit_ts = float("inf")

        for ex in exits:
            eid = str(ex["id"])
            fvec = (float(ex["vector_flujo_esperado"][0]), float(ex["vector_flujo_esperado"][1]))
            if len(ex.get("linea_salida", [])) == 2:
                ga, gb = tuple(ex["linea_salida"][0]), tuple(ex["linea_salida"][1])
                for k in range(1, len(obs_list)):
                    t2 = float(obs_list[k]["timestamp_sec"])
                    if t2 < min_exit_ts:
                        continue
                    p1 = tuple(obs_list[k - 1].get("punto_base") or obs_list[k - 1]["centroide"])
                    p2 = tuple(obs_list[k].get("punto_base") or obs_list[k]["centroide"])
                    alpha = segment_crossing_fraction(p1, p2, ga, gb, expected_direction=fvec)
                    if alpha is not None:
                        t1 = float(obs_list[k - 1]["timestamp_sec"])
                        tc = t1 + alpha * (t2 - t1)
                        if tc < best_exit_ts:
                            best_exit_ts = tc
                            best_exit = eid
                        break

        # Respaldo por presencia sostenida en `zona_salida` con dirección compatible
        if best_exit is None and exits:
            exit_votes: Counter[str] = Counter()
            for obs in obs_list:
                if float(obs["timestamp_sec"]) < min_exit_ts:
                    continue
                pt = tuple(obs.get("punto_base") or obs["centroide"])
                for ex in exits:
                    eid = str(ex["id"])
                    fvec = (float(ex["vector_flujo_esperado"][0]), float(ex["vector_flujo_esperado"][1]))
                    if not _direction_compatible(obs, fvec):
                        continue
                    if ex.get("zona_salida") and point_in_polygon(pt, ex["zona_salida"]):
                        exit_votes[eid] += 1
                        break
            if exit_votes:
                cand_exit, cnt_v = exit_votes.most_common(1)[0]
                if cnt_v >= 2:
                    best_exit = cand_exit

        if best_exit is not None:
            track_to_exit[str(tid)] = best_exit
            exit_counts[best_exit] = exit_counts.get(best_exit, 0) + 1
            if best_approach is not None:
                allowed = allowed_exits_by_acc.get(best_approach, set())
                if not allowed or best_exit in allowed:
                    od_counts[best_approach][best_exit] += 1

    # 3) Consolidar métricas por acceso
    por_acceso: dict[str, Any] = {}
    all_popularity: dict[str, dict[str, Any]] = {}
    total_in_lanes = sum(lane_counts.values())

    for acc in approaches:
        aid = str(acc["id"])
        lids = approach_lane_ids[aid]
        acc_total = sum(lane_counts[lid] for lid in lids)
        acc_active = sum(1 for lid in lids if lane_counts[lid] > 0)
        acc_pop: dict[str, dict[str, Any]] = {}
        for lid in lids:
            cnt = lane_counts[lid]
            pct_acc = round((cnt / acc_total) * 100.0, 2) if acc_total > 0 else 0.0
            pct_glob = round((cnt / total_in_lanes) * 100.0, 2) if total_in_lanes > 0 else 0.0
            acc_pop[lid] = {"nombre": lane_names[lid], "vehiculos": cnt, "porcentaje": pct_acc}
            all_popularity[lid] = {"nombre": lane_names[lid], "vehiculos": cnt, "porcentaje": pct_glob}

        best_lid = max(lids, key=lambda lid: lane_counts[lid]) if acc_total > 0 else None
        por_acceso[aid] = {
            "nombre": approach_names[aid],
            "cantidad_carriles": acc_active,
            "carriles_calibrados": len(lids),
            "vehiculos_en_carriles": acc_total,
            "popularidad_pista": acc_pop,
            "pista_mas_popular": lane_names[best_lid] if best_lid else "Sin flujo",
        }

    # 4) Matriz O–D con porcentajes por origen
    matriz_od: dict[str, dict[str, dict[str, Any]]] = {}
    for acc in approaches:
        aid = str(acc["id"])
        allowed = acc.get("movimientos_permitidos") or [str(ex["id"]) for ex in exits]
        tot_od = sum(od_counts[aid].get(eid, 0) for eid in allowed)
        matriz_od[aid] = {}
        for eid in allowed:
            cnt = od_counts[aid].get(eid, 0)
            matriz_od[aid][eid] = {
                "vehiculos": cnt,
                "porcentaje": round((cnt / tot_od) * 100.0, 2) if tot_od > 0 else 0.0,
            }

    salidas_summary = {
        str(ex["id"]): {
            "nombre": str(ex.get("nombre", ex["id"])),
            "carriles_calibrados": int(ex.get("carriles_calibrados", 1)),
            "vehiculos": exit_counts.get(str(ex["id"]), 0),
        }
        for ex in exits
    }

    active_lanes_total = sum(1 for c in lane_counts.values() if c > 0)
    most_pop_global = max(lane_counts, key=lambda lid: lane_counts[lid]) if total_in_lanes > 0 else None

    return {
        "cantidad_carriles": active_lanes_total,
        "carriles_calibrados": len(lane_counts),
        "vehiculos_en_carriles": total_in_lanes,
        "popularidad_pista": all_popularity,
        "pista_mas_popular": lane_names[most_pop_global] if most_pop_global else "Sin flujo",
        "por_acceso": por_acceso,
        "salidas": salidas_summary,
        "matriz_od": matriz_od,
        "track_a_acceso": track_to_approach,
        "track_a_carril": track_to_lane,
        "track_a_salida": track_to_exit,
    }


def run_phase2(
    clip_indices: set[int] | None = None,
    manifest_path: Path = MANIFEST_PATH,
    geometry_path: Path = GEOMETRY_CONFIG_PATH,
) -> dict[str, Any]:
    """Ejecuta la Fase 2 v3 para todos los clips con tracks cacheados."""
    t_phase = time.perf_counter()
    ensure_pipeline_dirs()
    geometry = read_json(geometry_path)
    entries = load_manifest(manifest_path, clip_indices=clip_indices)

    results_by_clip: dict[str, Any] = {}
    if phase_output_path(2).exists():
        try:
            results_by_clip = read_json(phase_output_path(2))
        except Exception:
            results_by_clip = {}

    for entry in entries:
        idx = int(entry["index"])
        tpath = track_cache_path(idx)
        if not tpath.exists():
            raise FileNotFoundError(
                f"Falta caché de Fase 1 para Clip #{idx:02d}: {tpath}. Ejecuta Fase 1 primero."
            )

        track_data = read_json(tpath)
        metrics = assign_dominant_lanes_for_clip(track_data, geometry)
        results_by_clip[str(idx)] = metrics

        acc_str = " | ".join(
            f"{aid}:{info['vehiculos_en_carriles']}v ({info['cantidad_carriles']}/{info['carriles_calibrados']}p)"
            for aid, info in metrics["por_acceso"].items()
        )
        print(f"  [Fase 2] Clip #{idx:02d} ({entry['horario_completo']}) -> {acc_str}")

    atomic_write_json(phase_output_path(2), results_by_clip)
    print(f"[Fase 2 v3] Fase completada en {time.perf_counter() - t_phase:.2f}s.")
    return results_by_clip


def main() -> int:
    parser = argparse.ArgumentParser(description="Fase 2 v3: Carriles multi-acceso y matriz O-D.")
    parser.parse_args()
    run_phase2()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
