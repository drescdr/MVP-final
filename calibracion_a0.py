#!/usr/bin/env python3
"""
CALIBRACIÓN Y CONTRATO OFICIAL A0 — Realidad Calibrada Cruce Tobalaba (MUT)
Hack Infra Futuro 2026 — Gemelo Digital Urbano

Construye y valida el escenario base oficial `A0` (`escenario_a0_realidad.json`)
sobre el motor unificado de `main` (`simulador_particulas.py` + `ondas.py`),
calibrado con las mediciones reales de visión computacional (`data_final`, 30 clips
de la cámara MUT Ledrium, filtrando la franja diurna de luz plena 13:00–18:00, N=11).

Además genera `contrato_comparacion_a0.json` con:
  - Variables INMUTABLES (Ceteris Paribus) que deben permanecer idénticas entre A0
    y cualquier escenario propuesto (A1, A2, ...) para que toda diferencia sea
    puramente efecto de la intervención vial.
  - Features / KPIs oficiales de comparación (flujo, demora veh/persona, LOS,
    velocidad de viaje, colas/ocupación, ondas a nodos vecinos y veredicto
    anti-traslado de taco).
  - Tabla de evidencia Antes (sin calibrar) vs. Después (A0 calibrado) vs. Real CV.

Uso:
    python calibracion_a0.py
"""

from __future__ import annotations

import copy
import json
import math
import statistics
import sys
from pathlib import Path

from simulador_particulas import Simulador

BASE_DIR = Path(__file__).resolve().parent
RAW_SCENARIO_PATH = BASE_DIR / "escenario_tobalaba.json"
A0_SCENARIO_PATH = BASE_DIR / "escenario_a0_realidad.json"
CONTRATO_PATH = BASE_DIR / "contrato_comparacion_a0.json"

# =============================================================================
# 1. DATOS REALES DE REFERENCIA (extraídos de `data_final`, cámara MUT v3)
# =============================================================================
# Régimen elegido: Punta Tarde Diurna (13:00–18:00, N=11 clips con plena luz solar).
# Motivo técnico: tras el atardecer invernal (~18:05 en el video del 04-08-2026),
# la oscuridad reduce la detección YOLO en el acceso lejano de Apoquindo
# (250 veh/h vs. 1.549 veh/h de día). La ventana 13:00–18:00 entrega datos limpios,
# carga vehicular alta y representativa para evaluar congestión e intervenciones.

DATOS_REALES_MUT = {
    "fuente": "data_final/analisis_trafico_mut.csv + data_final/flujos_mut_observados.json (CV v3 multi-acceso)",
    "regimen_elegido": "Punta Tarde Diurna (13:00–18:00)",
    "clips_regimen": 11,
    "clips_totales_video": 30,
    "accesos_medidos_camara": {
        "Apoquindo_in": {
            "nombre_real": "Av. Apoquindo (Entrada Oriente — 3 pistas)",
            "flujo_real_veh_h": 1549.1,
            "demanda_real_veh_h": 1620.0,
            "verde_real_s_por_min": 37.0,
            "detencion_real_s": 6.60,
            "carriles": 3,
        },
        "Providencia_in": {
            "nombre_real": "Av. Nueva Providencia (Entrada SO→NE — 3 pistas)",
            "flujo_real_veh_h": 703.6,
            "demanda_real_veh_h": 741.8,
            "verde_real_s_por_min": 41.8,
            "detencion_real_s": 3.33,
            "carriles": 3,
        },
        "Tobalaba_S_in": {
            "nombre_real": "Av. Tobalaba (Entrada Sur→Norte — 2 pistas Norte)",
            "flujo_real_veh_h": 294.5,
            "demanda_real_veh_h": 370.9,
            "verde_real_s_por_min": 20.0,
            "detencion_real_s": 15.60,
            "carriles": 2,
        },
    },
    "salidas_medidas_camara": {
        "Providencia_out": {"nombre_real": "Av. Nueva Providencia (Salida Poniente — 4 pistas)", "flujo_real_veh_h": 1549.1, "carriles": 4},
        "Vitacura_out": {"nombre_real": "Tajamar / Vitacura (Salida Poniente NW — 3 pistas)", "flujo_real_veh_h": 632.7, "carriles": 3},
        "Encomenderos_out": {"nombre_real": "Av. Encomenderos (Salida Norte — 2 pistas al Norte)", "flujo_real_veh_h": 594.5, "carriles": 2},
        "Apoquindo_out": {"nombre_real": "Av. Apoquindo (Salida Oriente — 3 pistas)", "flujo_real_veh_h": 376.4, "carriles": 3},
        "Tobalaba_S_out": {"nombre_real": "Av. Tobalaba Sur (Salida Sur — 1 pista)", "flujo_real_veh_h": 250.9, "carriles": 1},
    },
    "detencion_promedio_global_s": 12.0,
    "composicion_vehicular": {
        "auto": 0.8598,
        "bus": 0.0848,
        "camion": 0.0522,
        "moto": 0.0032,
    },
    "referencia_promedio_global_30_clips": {
        "Apoquindo_in": 714.0,
        "Providencia_in": 582.0,
        "Tobalaba_S_in": 254.0,
        "detencion_promedio_s": 8.0,
        "nota": "Incluye clips nocturnos 18:00–00:00; útil como referencia de valle/día completo.",
    },
}

# =============================================================================
# 2. PARÁMETROS FIJOS DE COMPARACIÓN (CETERIS PARIBUS)
# =============================================================================
PARAMETROS_FIJOS_A0 = {
    "seed_estandar": 42,
    "seeds_robustez": [42, 43, 44, 45, 46],
    "dt": 1,
    "warmup_s": 180,
    "ventana_evaluacion_s": 600,
    "margen_seguridad_m": 2.2,
    "entropia": 0.25,
    "entradas_veh_h": {
        "Apoquindo_in": 1610,
        "Providencia_in": 720,
        "Tobalaba_S_in": 300,
        "Vitacura_in": 0,       # En terreno Tajamar es salida unidireccional Poniente
        "Tajamar_in": 0,        # En terreno Encomenderos es salida unidireccional Norte
    },
    "probabilidad_tipo": dict(DATOS_REALES_MUT["composicion_vehicular"]),
}


def calcular_geh(sim_val: float, real_val: float) -> float:
    if sim_val + real_val <= 0.0:
        return 0.0
    return math.sqrt(2.0 * ((sim_val - real_val) ** 2) / (sim_val + real_val))


def construir_escenario_a0(base_cfg: dict) -> dict:
    """Construye el JSON del escenario A0 calibrado a partir de la geometría de `main`."""
    cfg = copy.deepcopy(base_cfg)
    cfg["nombre"] = "A0 — Realidad Calibrada Cruce Tobalaba MUT (Punta Tarde Diurna 13:00–18:00)"
    cfg["dt"] = PARAMETROS_FIJOS_A0["dt"]
    cfg["margen_seguridad"] = PARAMETROS_FIJOS_A0["margen_seguridad_m"]
    cfg["entropia"] = PARAMETROS_FIJOS_A0["entropia"]
    cfg["probabilidad_tipo"] = dict(PARAMETROS_FIJOS_A0["probabilidad_tipo"])

    # 0) Corrección topológica real: Tobalaba Norte es en realidad Av. Encomenderos
    #    y AMBAS vías van hacia el Norte (unidireccional salida Norte, ninguna hacia el Sur).
    #    Eliminamos `Tobalaba_N_in` y sus conectores entrantes, y renombramos `Tobalaba_N_out` -> `Encomenderos_out`.
    geom_tramos = cfg.get("geometria", {}).get("tramos", {})
    for obsoleto in (
        "Tobalaba_N_in",
        "cruce_Tobalaba_N_in_Tobalaba_S_out",
        "cruce_Tobalaba_N_in_Apoquindo_out",
        "cruce_Tobalaba_N_in_Providencia_out",
    ):
        cfg["tramos"].pop(obsoleto, None)
        cfg["rutas"].pop(obsoleto, None)
        cfg["entradas"].pop(obsoleto, None)
        geom_tramos.pop(obsoleto, None)

    if "Tobalaba_N_out" in cfg["tramos"]:
        spec_enc = cfg["tramos"].pop("Tobalaba_N_out")
        spec_enc["hasta"] = "SALIDA_ENCOMENDEROS"
        spec_enc["carriles"] = 2
        spec_enc["sentido"] = "normal"
        spec_enc["vel_kmh"] = 45
        spec_enc["etiqueta"] = "Av. Encomenderos (Salida Norte — 2 pistas al Norte)"
        cfg["tramos"]["Encomenderos_out"] = spec_enc
    geom_tramos.pop("Tobalaba_N_out", None)
    # Eje central del corredor Encomenderos (ambas vías en sentido Norte: y=0.415 -> y=0.0)
    geom_tramos["Encomenderos_out"] = [
        [0.478, 0.415],
        [0.418, 0.23],
        [0.351, 0.0],
    ]

    # Renombrar conectores hacia `Tobalaba_N_out` -> `Encomenderos_out`
    for cid in list(cfg["tramos"].keys()):
        if cid.endswith("_Tobalaba_N_out"):
            nuevo_cid = cid.replace("_Tobalaba_N_out", "_Encomenderos_out")
            cspec = cfg["tramos"].pop(cid)
            cspec["hasta"] = "Encomenderos_out"
            cspec["ruta_hacia"] = "Encomenderos_out"
            cspec["etiqueta"] = cspec.get("etiqueta", "").replace("Tobalaba_N_out", "Encomenderos_out")
            cfg["tramos"][nuevo_cid] = cspec
            if cid in cfg["rutas"]:
                cfg["rutas"].pop(cid)
            cfg["rutas"][nuevo_cid] = {"Encomenderos_out": 1.0}
            if cid in geom_tramos:
                pts = geom_tramos.pop(cid)
                if pts:
                    pts[-1] = [0.478, 0.415]
                geom_tramos[nuevo_cid] = pts

    # Limpiar posibles referencias residuales a `Tobalaba_N_out` en rutas de otros accesos
    for orig, dist in list(cfg["rutas"].items()):
        if isinstance(dist, dict):
            nueva_dist = {}
            for k, val in dist.items():
                nk = k.replace("Tobalaba_N_out", "Encomenderos_out")
                nueva_dist[nk] = val
            cfg["rutas"][orig] = nueva_dist

    # 1) Geometría física real (carriles, velocidades y etiquetas alineadas a cámara MUT)
    ajustes_tramos = {
        "Apoquindo_in":     {"carriles": 3, "vel_kmh": 45, "etiqueta": "Av. Apoquindo (Entrada Oriente — 3p)"},
        "Providencia_in":   {"carriles": 3, "vel_kmh": 45, "etiqueta": "Av. Nueva Providencia (Entrada SO — 3p)"},
        "Tobalaba_S_in":    {"carriles": 2, "vel_kmh": 40, "etiqueta": "Av. Tobalaba (Entrada Sur→Norte — 2p)"},
        "Vitacura_in":      {"carriles": 3, "vel_kmh": 45, "etiqueta": "Tajamar (Inactivo en A0 — sentido salida)"},
        "Tajamar_in":       {"carriles": 2, "vel_kmh": 45, "etiqueta": "Encomenderos Lateral (Inactivo en A0)"},
        "Providencia_out":  {"carriles": 4, "vel_kmh": 50, "etiqueta": "Av. Nueva Providencia (Salida Poniente — 4p)"},
        "Vitacura_out":     {"carriles": 3, "vel_kmh": 50, "etiqueta": "Tajamar / Vitacura (Salida Poniente — 3p)"},
        "Encomenderos_out": {"carriles": 2, "vel_kmh": 45, "etiqueta": "Av. Encomenderos (Salida Norte — 2p al Norte)"},
        "Apoquindo_out":    {"carriles": 3, "vel_kmh": 50, "etiqueta": "Av. Apoquindo (Salida Oriente — 3p)"},
        "Tobalaba_S_out":   {"carriles": 1, "vel_kmh": 45, "etiqueta": "Av. Tobalaba Sur (Salida Sur — 1p)"},
    }
    for tramo_id, props in ajustes_tramos.items():
        if tramo_id in cfg["tramos"]:
            cfg["tramos"][tramo_id].update(props)

    # Sincronizar carriles de conectores `cruce_*` con min(origen, destino)
    for cid, cspec in cfg["tramos"].items():
        if cid.startswith("cruce_"):
            c_de = cfg["tramos"][cspec["ruta_de"]]["carriles"]
            c_ha = cfg["tramos"][cspec["ruta_hacia"]]["carriles"]
            cspec["carriles"] = max(1, min(c_de, c_ha))

    # 2) Semáforo calibrado a tiempos reales 13:00–18:00 (2 fases operativas + despeje UOCT 3s/2s)
    #    Ciclo = 74s -> Fase 1: 44s verde (Apoquindo + Nueva Providencia)
    #                   Fase 2: 20s verde (Tobalaba Sur -> Norte; Encomenderos solo sale al Norte)
    cfg["semaforos"] = {
        "CRUCE_TOBALABA": {
            "ciclo": 74,
            "desfase": 0,
            "fases": [
                {
                    "ejes_in": ["Apoquindo_in", "Providencia_in"],
                    "dur_verde": 44,
                    "dur_amarillo": 3,
                    "dur_todo_rojo": 2,
                    "etiqueta": "Av. Apoquindo ↔ Av. Nueva Providencia",
                },
                {
                    "ejes_in": ["Tobalaba_S_in"],
                    "dur_verde": 20,
                    "dur_amarillo": 3,
                    "dur_todo_rojo": 2,
                    "etiqueta": "Av. Tobalaba (Sur → Norte)",
                },
            ],
        }
    }

    # 3) Demanda fija de referencia A0 (solo los 3 accesos reales medidos en 13:00–18:00)
    cfg["entradas"] = dict(PARAMETROS_FIJOS_A0["entradas_veh_h"])

    # 4) Matriz O-D empírica legal verificada con cámara MUT
    cfg["rutas"]["Apoquindo_in"] = {
        "cruce_Apoquindo_in_Providencia_out": 0.72,
        "cruce_Apoquindo_in_Vitacura_out": 0.20,
        "cruce_Apoquindo_in_Encomenderos_out": 0.08,
        "cruce_Apoquindo_in_Tobalaba_S_out": 0.0,
    }
    cfg["rutas"]["Providencia_in"] = {
        "cruce_Providencia_in_Apoquindo_out": 0.71,
        "cruce_Providencia_in_Tobalaba_S_out": 0.29,
        "cruce_Providencia_in_Encomenderos_out": 0.0,
    }
    cfg["rutas"]["Tobalaba_S_in"] = {
        "cruce_Tobalaba_S_in_Providencia_out": 0.43,
        "cruce_Tobalaba_S_in_Vitacura_out": 0.37,
        "cruce_Tobalaba_S_in_Apoquindo_out": 0.12,
        "cruce_Tobalaba_S_in_Encomenderos_out": 0.08,
    }

    # Metadatos explícitos para el backend/frontend
    cfg["aforos_reales"] = {
        k: v["flujo_real_veh_h"]
        for k, v in DATOS_REALES_MUT["accesos_medidos_camara"].items()
    }
    cfg["calibracion_meta"] = {
        "id": "A0",
        "regimen": DATOS_REALES_MUT["regimen_elegido"],
        "clips_base": DATOS_REALES_MUT["clips_regimen"],
        "fuente": DATOS_REALES_MUT["fuente"],
        "seed_estandar": PARAMETROS_FIJOS_A0["seed_estandar"],
        "warmup_s": PARAMETROS_FIJOS_A0["warmup_s"],
        "ventana_evaluacion_s": PARAMETROS_FIJOS_A0["ventana_evaluacion_s"],
    }
    return cfg


def evaluar_escenario_estable(
    cfg: dict,
    cambios: dict | None = None,
    seed: int = 42,
    warmup_s: int = 180,
    eval_s: int = 600,
) -> dict:
    """Corre un escenario bajo protocolo estable (warm-up + ventana de evaluación)
    y extrae todas las features oficiales de comparación (simulador + ondas)."""
    sim = Simulador(copy.deepcopy(cfg), seed=seed)
    if cambios:
        sim.aplicar_cambios(copy.deepcopy(cambios))

    sim.correr(warmup_s)
    ing_0 = dict(sim.ingresos_por_tramo)
    comp_0 = sim.completados
    pers_comp_0 = sim.personas_completadas
    rech_0 = dict(sim.rechazados_entrada)
    t_0 = sim.t

    # Muestras de velocidad y cola durante toda la ventana (invariantes a la fase final)
    vel_muestras: list[float] = []
    demora_acceso_muestras: dict[str, list[float]] = {
        k: [] for k in DATOS_REALES_MUT["accesos_medidos_camara"]
    }
    cola_suma_win: dict[str, float] = {
        t: 0.0 for t in sim.tramos if not t.startswith("cruce_")
    }
    cola_max_win: dict[str, float] = {
        t: 0.0 for t in sim.tramos if not t.startswith("cruce_")
    }

    for _ in range(eval_s):
        sim.paso()
        if sim.vehiculos:
            vel_muestras.append(sum(v.vel * 3.6 for v in sim.vehiculos) / len(sim.vehiculos))
        for tramo in cola_suma_win:
            c_m = sim.cola_metros(tramo)
            cola_suma_win[tramo] += c_m
            if c_m > cola_max_win[tramo]:
                cola_max_win[tramo] = c_m
        for v in sim.vehiculos:
            if v.tramo in demora_acceso_muestras:
                largo_t = float(sim.tramos[v.tramo]["largo"])
                if v.pos >= largo_t - 25.0:
                    demora_acceso_muestras[v.tramo].append(max(0.0, v.tiempo_viaje - v.tiempo_libre))

    met = sim.metricas()
    ond = sim.ondas()
    dt_h = max((sim.t - t_0) / 3600.0, 1e-6)

    # Velocidad media de viaje desde tiempos O-D completados (invariante a fase semafórica)
    od_vals = list(met["tiempos_od"].values())
    od_n = sum(o["n"] for o in od_vals)
    vel_viaje_kmh = (
        sum(o["vel_prom_kmh"] * o["n"] for o in od_vals) / od_n
        if od_n > 0 else (statistics.mean(vel_muestras) if vel_muestras else 0.0)
    )

    por_segmento: dict[str, dict] = {}
    for tramo, c in met["por_calle"].items():
        largo = max(float(c["largo_m"]), 1.0)
        flujo_win = (sim.ingresos_por_tramo[tramo] - ing_0.get(tramo, 0)) / dt_h
        rech_win = sim.rechazados_entrada[tramo] - rech_0.get(tramo, 0)
        cola_prom_w = cola_suma_win.get(tramo, 0.0) / max(eval_s, 1)
        cola_max_w = cola_max_win.get(tramo, 0.0)
        ocup_max_pct = min(100.0, (cola_max_w / largo) * 100.0)
        por_segmento[tramo] = {
            "flujo_veh_h": round(flujo_win, 1),
            "cola_prom_m": round(cola_prom_w, 1),
            "cola_max_m": round(cola_max_w, 1),
            "ocupacion_max_pct": round(ocup_max_pct, 1),
            "rechazados_ventana": int(rech_win),
            "spillback_critico": bool(ocup_max_pct >= 70.0),
            "demora_acceso_s": (
                round(statistics.mean(demora_acceso_muestras[tramo]), 2)
                if tramo in demora_acceso_muestras and demora_acceso_muestras[tramo]
                else None
            ),
        }

    # Flujos salientes y congestión en nodos adyacentes desde ondas.py
    ondas_nodos = {}
    for n in ond["nodos_adyacentes"]:
        ondas_nodos[n["id"]] = {
            "flujo_entrante_vecino_vh": n["flujo_entrante_vh"],
            "v_entrante_kmh": n["v_entrante_kmh"],
            "congestion_pct": round(n["congestion"] * 100.0, 1),
            "los": n["los"],
            "magnitud_peloton": n["magnitud_llegada"],
            "offset_ola_verde_s": n["offset_ola_verde_s"],
        }

    accesos_activos = [
        t for t, tasa in cfg.get("entradas", {}).items()
        if tasa > 0 and t in por_segmento
    ]
    ocup_max_accesos_pct = max(
        (por_segmento[t]["ocupacion_max_pct"] for t in accesos_activos),
        default=0.0,
    )
    max_cong_vecino_pct = max(
        (v["congestion_pct"] for v in ondas_nodos.values()),
        default=0.0,
    )

    return {
        "seed": seed,
        "warmup_s": warmup_s,
        "ventana_eval_s": eval_s,
        "resumen_global": {
            "generados_totales": met["generados"],
            "completados_ventana": sim.completados - comp_0,
            "throughput_veh_h": round((sim.completados - comp_0) / dt_h, 1),
            "throughput_personas_h": round((sim.personas_completadas - pers_comp_0) / dt_h, 1),
            "pendientes_en_red": met["pendientes_en_red"],
            "demora_prom_veh_s": met["demora_prom_s_por_vehiculo"],
            "demora_prom_persona_s": met["demora_prom_s_por_persona"],
            "tiempo_viaje_prom_s": met["tiempo_viaje_prom_s"],
            "vel_media_viaje_kmh": round(vel_viaje_kmh, 1),
            "vel_media_red_kmh": round(statistics.mean(vel_muestras), 1) if vel_muestras else 0.0,
            "los_global": met["los_global"],
            "ocupacion_max_acceso_pct": round(ocup_max_accesos_pct, 1),
            "congestion_max_nodo_vecino_pct": round(max_cong_vecino_pct, 1),
            "rechazados_ventana": sum(por_segmento[t]["rechazados_ventana"] for t in accesos_activos),
        },
        "por_segmento": por_segmento,
        "ondas_central": ond["central"],
        "ondas_nodos_vecinos": ondas_nodos,
    }


def evaluar_calibracion_vs_real(cfg: dict, seeds: list[int]) -> dict:
    """Evalúa un escenario contra `DATOS_REALES_MUT` promediando sobre múltiples seeds."""
    corridas = [
        evaluar_escenario_estable(
            cfg,
            seed=sd,
            warmup_s=PARAMETROS_FIJOS_A0["warmup_s"],
            eval_s=PARAMETROS_FIJOS_A0["ventana_evaluacion_s"],
        )
        for sd in seeds
    ]

    tabla_accesos = {}
    gehs, errs = [], []
    for tramo, real_info in DATOS_REALES_MUT["accesos_medidos_camara"].items():
        sim_q = statistics.mean(c["por_segmento"][tramo]["flujo_veh_h"] for c in corridas)
        sim_dem = statistics.mean(
            c["por_segmento"][tramo]["demora_acceso_s"] or 0.0 for c in corridas
        )
        real_q = real_info["flujo_real_veh_h"]
        err_pct = ((sim_q - real_q) / real_q) * 100.0
        g = calcular_geh(sim_q, real_q)
        gehs.append(g)
        errs.append(abs(err_pct))
        tabla_accesos[tramo] = {
            "nombre_real": real_info["nombre_real"],
            "flujo_real_veh_h": real_q,
            "flujo_sim_veh_h": round(sim_q, 1),
            "error_relativo_pct": round(err_pct, 2),
            "geh": round(g, 2),
            "estado_geh": "calibrado" if g < 5.0 else ("aceptable" if g < 10.0 else "descalibrado"),
            "detencion_real_s": real_info["detencion_real_s"],
            "demora_sim_acceso_s": round(sim_dem, 2),
        }

    # Salidas reales vs. ondas salientes del simulador
    mapa_salidas_ondas = {
        "Providencia_out": "Providencia",
        "Vitacura_out": "Vitacura",
        "Encomenderos_out": "Encomenderos",
        "Apoquindo_out": "Apoquindo",
        "Tobalaba_S_out": "Tobalaba_S",
    }
    tabla_salidas = {}
    for tramo_out, real_info in DATOS_REALES_MUT["salidas_medidas_camara"].items():
        nodo = mapa_salidas_ondas[tramo_out]
        sim_out = statistics.mean(
            c["ondas_nodos_vecinos"].get(nodo, {}).get("flujo_entrante_vecino_vh", 0.0)
            for c in corridas
        )
        real_out = real_info["flujo_real_veh_h"]
        err_out = ((sim_out - real_out) / real_out) * 100.0 if real_out > 0 else 0.0
        tabla_salidas[tramo_out] = {
            "nombre_real": real_info["nombre_real"],
            "flujo_real_veh_h": real_out,
            "flujo_sim_onda_veh_h": round(sim_out, 1),
            "error_relativo_pct": round(err_out, 1),
            "geh": round(calcular_geh(sim_out, real_out), 2),
        }

    demora_sim_glob = statistics.mean(c["resumen_global"]["demora_prom_veh_s"] for c in corridas)
    real_det_glob = DATOS_REALES_MUT["detencion_promedio_global_s"]

    return {
        "seeds_evaluadas": seeds,
        "geh_promedio_accesos": round(statistics.mean(gehs), 2),
        "pct_accesos_geh_menor_5": round(sum(1 for g in gehs if g < 5.0) / len(gehs) * 100.0, 1),
        "error_relativo_medio_flujo_pct": round(statistics.mean(errs), 2),
        "demora_sim_global_s": round(demora_sim_glob, 2),
        "detencion_real_global_s": real_det_glob,
        "error_demora_pct": round(((demora_sim_glob - real_det_glob) / real_det_glob) * 100.0, 1),
        "vel_media_viaje_kmh": round(
            statistics.mean(c["resumen_global"]["vel_media_viaje_kmh"] for c in corridas), 1
        ),
        "throughput_global_veh_h": round(
            statistics.mean(c["resumen_global"]["throughput_veh_h"] for c in corridas), 1
        ),
        "accesos": tabla_accesos,
        "salidas_ondas": tabla_salidas,
    }


def comparar_contra_a0(
    cfg_a0: dict,
    cambios: dict,
    nombre_propuesta: str,
    seed: int = 42,
) -> dict:
    """Compara A0 vs. una intervención bajo demanda estrictamente idéntica (CRN)."""
    res_a0 = evaluar_escenario_estable(
        cfg_a0,
        cambios=None,
        seed=seed,
        warmup_s=PARAMETROS_FIJOS_A0["warmup_s"],
        eval_s=PARAMETROS_FIJOS_A0["ventana_evaluacion_s"],
    )
    res_prop = evaluar_escenario_estable(
        cfg_a0,
        cambios=cambios,
        seed=seed,
        warmup_s=PARAMETROS_FIJOS_A0["warmup_s"],
        eval_s=PARAMETROS_FIJOS_A0["ventana_evaluacion_s"],
    )

    g0 = res_a0["resumen_global"]
    g1 = res_prop["resumen_global"]

    def delta_pct(a: float, b: float) -> float:
        return round(((b - a) / a) * 100.0, 1) if abs(a) > 1e-6 else 0.0

    # Regla anti-traslado de taco:
    # Veto si algún acceso sube ocupación >= 70% (spillback) o si algún nodo vecino
    # empeora su congestión > +10 puntos porcentuales respecto a A0.
    alertas_traslado = []
    for tramo, seg1 in res_prop["por_segmento"].items():
        seg0 = res_a0["por_segmento"].get(tramo, {})
        if seg1["ocupacion_max_pct"] >= 70.0 and seg1["ocupacion_max_pct"] > seg0.get("ocupacion_max_pct", 0.0) + 5.0:
            alertas_traslado.append(
                f"Spillback en {tramo} ({seg0.get('ocupacion_max_pct', 0):.0f}% → {seg1['ocupacion_max_pct']:.0f}%)"
            )
    for nodo, n1 in res_prop["ondas_nodos_vecinos"].items():
        n0 = res_a0["ondas_nodos_vecinos"].get(nodo, {})
        diff_c = n1["congestion_pct"] - n0.get("congestion_pct", 0.0)
        if diff_c > 10.0:
            alertas_traslado.append(
                f"Congestión desplazada a nodo vecino {nodo} ({n0.get('congestion_pct', 0):.1f}% → {n1['congestion_pct']:.1f}%)"
            )

    if alertas_traslado:
        veredicto = "TACO_TRASLADADO"
    elif g1["demora_prom_veh_s"] < g0["demora_prom_veh_s"] - 0.3 and g1["throughput_veh_h"] >= g0["throughput_veh_h"] * 0.98:
        veredicto = "MEJORA_SIN_TRASLADO"
    elif g1["demora_prom_veh_s"] > g0["demora_prom_veh_s"] + 0.5:
        veredicto = "DEGRADACION_RED"
    else:
        veredicto = "NEUTRO"

    return {
        "propuesta": nombre_propuesta,
        "seed": seed,
        "demanda_identica_verificada": g0["generados_totales"] == g1["generados_totales"],
        "a0": g0,
        "propuesta_resumen": g1,
        "deltas": {
            "throughput_veh_h": round(g1["throughput_veh_h"] - g0["throughput_veh_h"], 1),
            "throughput_pct": delta_pct(g0["throughput_veh_h"], g1["throughput_veh_h"]),
            "demora_veh_s": round(g1["demora_prom_veh_s"] - g0["demora_prom_veh_s"], 2),
            "demora_veh_pct": delta_pct(g0["demora_prom_veh_s"], g1["demora_prom_veh_s"]),
            "demora_persona_s": round(g1["demora_prom_persona_s"] - g0["demora_prom_persona_s"], 2),
            "demora_persona_pct": delta_pct(g0["demora_prom_persona_s"], g1["demora_prom_persona_s"]),
            "vel_viaje_kmh": round(g1["vel_media_viaje_kmh"] - g0["vel_media_viaje_kmh"], 1),
            "vel_viaje_pct": delta_pct(g0["vel_media_viaje_kmh"], g1["vel_media_viaje_kmh"]),
            "ocupacion_max_acceso_pp": round(g1["ocupacion_max_acceso_pct"] - g0["ocupacion_max_acceso_pct"], 1),
            "congestion_vecino_max_pp": round(g1["congestion_max_nodo_vecino_pct"] - g0["congestion_max_nodo_vecino_pct"], 1),
        },
        "veredicto_anti_traslado": veredicto,
        "alertas_traslado": alertas_traslado,
    }


def main() -> int:
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")

    with RAW_SCENARIO_PATH.open("r", encoding="utf-8") as fh:
        raw_cfg = json.load(fh)

    cfg_a0 = construir_escenario_a0(raw_cfg)
    with A0_SCENARIO_PATH.open("w", encoding="utf-8") as fh:
        json.dump(cfg_a0, fh, ensure_ascii=False, indent=2)

    seeds = PARAMETROS_FIJOS_A0["seeds_robustez"]
    eval_antes = evaluar_calibracion_vs_real(raw_cfg, seeds)
    eval_despues = evaluar_calibracion_vs_real(cfg_a0, seeds)

    # Pruebas de sensibilidad Ceteris Paribus sobre A0
    pruebas = [
        comparar_contra_a0(
            cfg_a0,
            cambios={
                "semaforos": {
                    "CRUCE_TOBALABA": {
                        "ciclo": 62,
                        "desfase": 0,
                        "fases": [
                            {"ejes_in": ["Apoquindo_in", "Providencia_in"], "dur_verde": 36, "dur_amarillo": 3, "dur_todo_rojo": 2, "etiqueta": "Av. Apoquindo ↔ Av. Nueva Providencia"},
                            {"ejes_in": ["Tobalaba_S_in"], "dur_verde": 16, "dur_amarillo": 3, "dur_todo_rojo": 2, "etiqueta": "Av. Tobalaba (Sur → Norte)"},
                        ],
                    }
                }
            },
            nombre_propuesta="A1 — Ciclo ágil UOCT (36s/16s, ciclo 62s)",
        ),
        comparar_contra_a0(
            cfg_a0,
            cambios={"carriles": {"Apoquindo_in": {"totales": 3, "activos": 2, "sentido": "normal"}}},
            nombre_propuesta="A2 — Obra vial: cierre 1 pista Apoquindo_in (3→2)",
        ),
        comparar_contra_a0(
            cfg_a0,
            cambios={
                "semaforos": {
                    "CRUCE_TOBALABA": {
                        "ciclo": 86,
                        "desfase": 0,
                        "fases": [
                            {"ejes_in": ["Apoquindo_in", "Providencia_in"], "dur_verde": 66, "dur_amarillo": 3, "dur_todo_rojo": 2, "etiqueta": "Av. Apoquindo ↔ Av. Nueva Providencia"},
                            {"ejes_in": ["Tobalaba_S_in"], "dur_verde": 10, "dur_amarillo": 3, "dur_todo_rojo": 2, "etiqueta": "Av. Tobalaba (Sur → Norte)"},
                        ],
                    }
                }
            },
            nombre_propuesta="A3 — Desbalance extremo (66s Apoquindo / 10s Tobalaba)",
        ),
    ]

    contrato = {
        "version": "1.0",
        "escenario_base_archivo": A0_SCENARIO_PATH.name,
        "regimen_referencia": {
            "nombre": DATOS_REALES_MUT["regimen_elegido"],
            "clips_n": DATOS_REALES_MUT["clips_regimen"],
            "justificacion": (
                "Franja 13:00–18:00 con plena luz solar en el video MUT (04-08-2026), "
                "evitando subdetección nocturna tras las 18:05 y manteniendo demanda alta "
                "y representativa para evaluar congestión e intervenciones."
            ),
            "referencia_global_30_clips": DATOS_REALES_MUT["referencia_promedio_global_30_clips"],
        },
        "variables_fijas_ceteris_paribus": PARAMETROS_FIJOS_A0,
        "variables_modificables_intervencion": [
            "semaforos (dur_verde, dur_amarillo, dur_todo_rojo, ciclo, desfase)",
            "carriles (carriles activos por tramo y sentido reversible)",
            "rutas (prohibición o reasignación de virajes en caliente)",
            "ocupacion_maxima / tramos_ocultos (cierres parciales o totales por obras)",
        ],
        "features_comparacion_oficiales": [
            {"id": "throughput_veh_h", "unidad": "veh/h", "direccion_mejora": "mayor", "descripcion": "Vehículos descargados fuera de la red por hora"},
            {"id": "demora_prom_veh_s", "unidad": "s/veh", "direccion_mejora": "menor", "descripcion": "Demora promedio sobre velocidad libre + Nivel de Servicio HCM (A–F)"},
            {"id": "demora_prom_persona_s", "unidad": "s/persona", "direccion_mejora": "menor", "descripcion": "Demora ponderada por pasajeros (auto=1.4, bus=32.0)"},
            {"id": "vel_media_viaje_kmh", "unidad": "km/h", "direccion_mejora": "mayor", "descripcion": "Velocidad media de viaje sobre recorridos O-D completados (invariante a fase)"},
            {"id": "ocupacion_max_acceso_pct", "unidad": "% cuadra", "direccion_mejora": "menor", "descripcion": "Ocupación máxima de cola por acceso (umbral crítico spillback = 70%)"},
            {"id": "congestion_max_nodo_vecino_pct", "unidad": "% saturación", "direccion_mejora": "menor", "descripcion": "Congestión máxima propagada a intersecciones vecinas vía ondas.py + offset Ola Verde"},
        ],
        "regla_veto_anti_traslado": {
            "umbral_spillback_acceso_pct": 70.0,
            "umbral_alza_congestion_vecino_pp": 10.0,
            "descripcion": "Rechaza automáticamente cualquier intervención que reduzca la demora central a costa de saturar >=70% un acceso o subir >+10 pp la congestión de un nodo adyacente.",
        },
        "calibracion_antes_sin_calibrar": eval_antes,
        "calibracion_despues_a0": eval_despues,
        "pruebas_sensibilidad_ceteris_paribus": pruebas,
    }

    with CONTRATO_PATH.open("w", encoding="utf-8") as fh:
        json.dump(contrato, fh, ensure_ascii=False, indent=2)

    print("=" * 78)
    print("  CALIBRACIÓN OFICIAL A0 — CRUCE TOBALABA MUT (PUNTA TARDE DIURNA 13:00-18:00)")
    print("=" * 78)
    print(f"ANTES (escenario_tobalaba.json): GEH prom = {eval_antes['geh_promedio_accesos']:.2f} | "
          f"Error flujo = {eval_antes['error_relativo_medio_flujo_pct']:.1f}% | "
          f"Demora = {eval_antes['demora_sim_global_s']:.1f}s (real {eval_antes['detencion_real_global_s']:.1f}s)")
    print(f"DESPUÉS (A0 calibrado):          GEH prom = {eval_despues['geh_promedio_accesos']:.2f} | "
          f"Error flujo = {eval_despues['error_relativo_medio_flujo_pct']:.1f}% | "
          f"Demora = {eval_despues['demora_sim_global_s']:.1f}s (real {eval_despues['detencion_real_global_s']:.1f}s)")
    print("\n--- Detalle por acceso medido en cámara (promedio 5 seeds: 42..46) ---")
    for tr, info in eval_despues["accesos"].items():
        print(f"  {tr:15s}: Real={info['flujo_real_veh_h']:6.1f} | A0={info['flujo_sim_veh_h']:6.1f} v/h | "
              f"Err={info['error_relativo_pct']:+5.1f}% | GEH={info['geh']:4.2f} ({info['estado_geh']}) | "
              f"Dem A0={info['demora_sim_acceso_s']:4.1f}s vs Det Real={info['detencion_real_s']:4.1f}s")
    print("\n--- Salidas / Ondas a nodos vecinos (A0 vs cámara MUT) ---")
    for tr, info in eval_despues["salidas_ondas"].items():
        print(f"  {tr:15s}: Real={info['flujo_real_veh_h']:6.1f} | A0 Onda={info['flujo_sim_onda_veh_h']:6.1f} v/h | "
              f"Err={info['error_relativo_pct']:+5.1f}% | GEH={info['geh']:4.2f}")
    print("\n--- Pruebas Ceteris Paribus (misma demanda/seed=42) ---")
    for p in pruebas:
        d = p["deltas"]
        print(f"  {p['propuesta']}")
        print(f"    Demanda idéntica (CRN): {p['demanda_identica_verificada']} (gen A0={p['a0']['generados_totales']} vs prop={p['propuesta_resumen']['generados_totales']})")
        print(f"    Throughput: {p['a0']['throughput_veh_h']} -> {p['propuesta_resumen']['throughput_veh_h']} v/h ({d['throughput_pct']:+.1f}%) | "
              f"Demora veh: {p['a0']['demora_prom_veh_s']}s -> {p['propuesta_resumen']['demora_prom_veh_s']}s ({d['demora_veh_pct']:+.1f}%) | "
              f"Vel: {p['a0']['vel_media_viaje_kmh']} -> {p['propuesta_resumen']['vel_media_viaje_kmh']} km/h | "
              f"Cola max: {p['a0']['ocupacion_max_acceso_pct']}% -> {p['propuesta_resumen']['ocupacion_max_acceso_pct']}% | "
              f"Veredicto: {p['veredicto_anti_traslado']}")
        if p["alertas_traslado"]:
            print(f"    Alertas: {p['alertas_traslado']}")
    print(f"\nArchivos generados:\n  - {A0_SCENARIO_PATH}\n  - {CONTRATO_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
