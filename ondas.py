"""Modelo de ondas del sistema vial — adaptación del modelo de ondasinter.py.

Recibe el estado actual del simulador (flujos por corredor, colas, velocidades)
y produce una representación aproximada de ondas del sistema vial:
- Ondas entrantes hacia la intersección principal (CRUCE_TOBALABA)
- Ondas salientes desde la intersección principal (superposición vía rutas `cruce_*`)
- Estado de las intersecciones adyacentes (congestión, flujo, velocidad, offset ola verde)

El modelo usa el ajuste HCM de ondasinter.py (`eec8b05`, menor desvío de fase):
- 'descarga_fisica': centroide físico de descarga de cola tras el rojo
- 'hibrido_hcm'    : acoplamiento con d1 + d2 y sin truncamiento X <= 0.85
"""

import math
import cmath

Q_SAT = 1800.0          # Capacidad de saturación por carril [veh/h/pista]
V_LIBRE = 13.89         # Velocidad en flujo libre: 50 km/h [m/s]
D_DISP = 0.0018         # Coeficiente de dispersión de pelotones [1/m]
ARMONICOS = (1, 2, 3)    # Armónicos complejos para conformar "bloques" de autos

# Selector de ajuste (de ondasinter.py)
MODO_AJUSTE = 'descarga_fisica'
T_EVAL_H = 0.25         # Horizonte de evaluación HCM para d2 [h] (15 min)


def calcular_fase_centroide_s(
    flujo_vh,
    verde_rel,
    t_inicio_verde=0.0,
    ciclo=72.0,
    modo=MODO_AJUSTE,
    q_sat=Q_SAT,
):
    """Reemplaza el centroide fijo g/2 por el instante físico de paso del centro
    de masa del pelotón descargado tras la fase roja:
      - 'descarga_fisica': t_pico = t_inicio_verde + 0.5 * min(g, q*(C - g)/(s - q))
      - 'hibrido_hcm'    : t_pico = t_inicio_verde + d1 + d2 (incluye cola interciclo)
    """
    g_verde = verde_rel * ciclo
    r_rojo = max(0.0, ciclo - g_verde)

    if modo == 'hibrido_hcm':
        c = max(q_sat * verde_rel, 1.0)
        X_hcm = flujo_vh / c
        d1 = 0.5 * ciclo * ((1.0 - verde_rel) ** 2) / max(1.0 - min(1.0, X_hcm) * verde_rel, 1e-6)
        rad = (X_hcm - 1.0) ** 2 + (8.0 * 0.5 * 1.0 * X_hcm) / (c * T_EVAL_H)
        d2 = 900.0 * T_EVAL_H * ((X_hcm - 1.0) + math.sqrt(rad))
        dt_fase = d1 + d2
    else:
        t_despeje = (flujo_vh * r_rojo) / max(q_sat - flujo_vh, 1.0)
        dt_fase = 0.5 * min(g_verde, t_despeje)

    t_pico_ciclo = (t_inicio_verde + dt_fase) % ciclo
    return t_pico_ciclo, dt_fase


def velocidad_y_congestion(flujo_vh, verde_rel=None, modo=MODO_AJUSTE, q_sat=Q_SAT, v_libre=V_LIBRE):
    """Calcula la velocidad de propagación de la onda y el grado de saturación X.
    En modo 'hibrido_hcm' se elimina el truncamiento X <= 0.85 usando c = q_sat * verde_rel.
    """
    if modo == 'hibrido_hcm' and verde_rel is not None:
        c_cap = max(q_sat * verde_rel, 1.0)
        X_real = flujo_vh / c_cap
        X_vel = min(X_real, 1.0)
    elif verde_rel is not None:
        c_cap = max(q_sat * verde_rel, 1.0)
        X_real = min(flujo_vh / c_cap, 0.85)
        X_vel = X_real
    else:
        X_real = min(flujo_vh / max(q_sat, 1.0), 0.85)
        X_vel = X_real

    v = v_libre * (1.0 - 0.45 * (X_vel ** 1.3))
    return v, X_real


def coeficientes_onda_compleja(flujo, t_pico_s, verde_rel, omega, armonicos=ARMONICOS):
    """Descompone el bloque periódico de autos en nivel medio c0 y armónicos complejos c_n.
    Con convención exp(-i*omega*t), un pico en t = t_pico_s tiene fase +omega*t_pico_s."""
    fase = omega * t_pico_s
    cn = {}
    for n in armonicos:
        sinc_term = math.sin(math.pi * n * verde_rel) / (math.pi * n * verde_rel)
        suavizado = math.exp(-0.12 * (n ** 2))
        amplitud_n = 2.0 * flujo * sinc_term * suavizado
        cn[n] = amplitud_n * cmath.exp(1j * n * fase)
    return flujo, cn


def evaluar_onda(onda, s, t, armonicos=ARMONICOS, d_disp=D_DISP, q_sat=Q_SAT):
    """Evalúa el flujo instantáneo [veh/h] y el fasor fundamental en posición s [m]
    y tiempo t [s]. s > 0 propaga hacia adelante; s < 0 retropropaga al origen."""
    k = onda['k']
    omega = onda['omega']
    val = onda['flujo_medio']
    psi1 = complex(0.0, 0.0)

    for n in armonicos:
        if s >= 0:
            factor_disp = math.exp(-d_disp * (n ** 2) * s)
        else:
            factor_disp = math.exp(0.35 * d_disp * (n ** 2) * abs(s))
        termino = onda['cn'][n] * factor_disp * cmath.exp(1j * n * (k * s - omega * t))
        val += termino.real
        if n == 1:
            psi1 = termino

    return max(0.0, min(q_sat, val)), psi1


def _angulo_segmento(p0, p1):
    return math.atan2(p1[1] - p0[1], p1[0] - p0[0])


def _tipo_maniobra_geom(cfg, origen, destino):
    """Clasifica el viraje (recto/derecha/izquierda) usando la geometría de los tramos."""
    pts_in = cfg.get('geometria', {}).get('tramos', {}).get(origen)
    pts_out = cfg.get('geometria', {}).get('tramos', {}).get(destino)
    if not pts_in or not pts_out or len(pts_in) < 2 or len(pts_out) < 2:
        return 'recto'
    ang_in = _angulo_segmento(pts_in[-2], pts_in[-1])
    ang_out = _angulo_segmento(pts_out[0], pts_out[1])
    turn = (ang_out - ang_in + math.pi) % (2 * math.pi) - math.pi
    deg = math.degrees(turn)
    if abs(deg) < 45.0:
        return 'recto'
    if 45.0 <= abs(deg) <= 135.0:
        return 'derecha' if deg > 0 else 'izquierda'
    return 'izquierda'


RETARDO_MANIOBRA_S = {'recto': 2.0, 'derecha': 5.0, 'izquierda': 9.0}


def _street_of(tramo):
    return tramo.replace('_in', '').replace('_out', '')


def _brazo_de(tramo, cfg):
    """Devuelve el ángulo del corredor respecto al centro del cruce (radianes)."""
    pts = cfg.get('geometria', {}).get('tramos', {}).get(tramo)
    if not pts:
        return 0.0
    centro = cfg.get('geometria', {}).get('centro_cruce', [0.5, 0.5])
    if tramo.endswith('_in'):
        far = pts[0]
    else:
        far = pts[-1]
    return math.atan2(far[1] - centro[1], far[0] - centro[0])


def _fase_por_tramo(sem):
    """Devuelve {tramo_in: (inicio_s, dur_verde_s, idx)} para el semáforo actual."""
    info = {}
    acum = 0.0
    for idx, fase in enumerate(sem.fases):
        for tramo in fase.get('ejes_in', []):
            info[tramo] = (acum, fase.get('dur_verde', 0.0), idx)
        acum += fase.get('dur_verde', 0.0) + fase.get('dur_amarillo', 0.0) + fase.get('dur_todo_rojo', 0.0)
    return info


def construir_ondas(sim, q_sat=Q_SAT, v_libre=V_LIBRE, d_disp=D_DISP, armonicos=ARMONICOS, modo=MODO_AJUSTE):
    """Construye la representación de ondas del sistema vial con ajuste HCM
    (`calcular_fase_centroide_s`, menor desvío de fase) a partir del simulador.

    Retorna un dict serializable en JSON con:
      - t: segundo de simulación
      - modo_ajuste: 'descarga_fisica' o 'hibrido_hcm'
      - central: estado de la intersección principal
      - corredores: lista por calle con ondas entrantes/salientes y muestras
      - nodos_adyacentes: estado de cada intersección adyacente
    """
    cfg = sim.cfg
    met = sim.metricas()
    por_calle = met.get('por_calle', {})
    tramos_cfg = cfg.get('tramos', {})

    # --- Corredores (calles) emparejados por nombre de calle ---
    # Solo calles reales (_in / _out); los tramos-ruta de cruce (cruce_*) no son calles
    streets = {}
    for tramo in tramos_cfg:
        if tramo.startswith('cruce_'):
            continue
        street = _street_of(tramo)
        if street not in streets:
            streets[street] = {'id': street, 'tramo_in': None, 'tramo_out': None}
        if tramo.endswith('_in'):
            streets[street]['tramo_in'] = tramo
        elif tramo.endswith('_out'):
            streets[street]['tramo_out'] = tramo

    # --- Semáforo principal y fases ---
    sem_principal = None
    for _, sem in sim.semaforos.items():
        sem_principal = sem
        break
    ciclo = float(sem_principal.ciclo) if sem_principal else 74.0
    omega = 2.0 * math.pi / ciclo
    fase_info = _fase_por_tramo(sem_principal) if sem_principal else {}

    # --- Ondas entrantes por corredor ---
    ondas_entrada = {}
    for street, info in streets.items():
        tramo_in = info['tramo_in']
        if not tramo_in or tramo_in not in por_calle:
            continue
        flujo = float(por_calle[tramo_in].get('flujo_sim_veh_h', 0.0))
        carriles_in = max(1, int(sim.carriles_activos.get(tramo_in, 1))) if hasattr(sim, 'carriles_activos') else 1
        q_sat_in = q_sat * carriles_in

        inicio, dur_verde, _ = fase_info.get(tramo_in, (0.0, ciclo * 0.4, 0))
        verde_rel = max(0.08, dur_verde / ciclo) if ciclo > 0 else 0.4
        # Centroide físico de descarga tras la fase roja (ajuste HCM eec8b05)
        t_pico_s, dt_fase = calcular_fase_centroide_s(
            flujo, verde_rel, inicio, ciclo, modo=modo, q_sat=q_sat_in
        )

        v_in, x_in = velocidad_y_congestion(flujo, verde_rel, modo, q_sat_in, v_libre)
        c0, cn = coeficientes_onda_compleja(flujo, t_pico_s, verde_rel, omega, armonicos)
        ondas_entrada[tramo_in] = {
            'flujo_medio': c0,
            'cn': cn,
            'velocidad': v_in,
            'congestion': x_in,
            't_pico_s': t_pico_s,
            'dt_fase_s': dt_fase,
            'k': omega / v_in,
            'omega': omega,
            'q_sat_efectiva': q_sat_in,
        }

    # --- Ondas salientes por corredor (superposición vía rutas `cruce_*`) ---
    rutas = sim.rutas
    ondas_salida = {}
    for street, info in streets.items():
        tramo_out = info['tramo_out']
        if not tramo_out:
            continue
        c0_sal = 0.0
        cn_sal = {n: complex(0.0, 0.0) for n in armonicos}
        for tramo_in, dist in rutas.items():
            if tramo_in not in ondas_entrada or not isinstance(dist, dict):
                continue
            total_dist = sum(max(0.0, float(val)) for val in dist.values())
            if total_dist <= 0.0:
                continue
            p_raw = 0.0
            for dest_key, prob in dist.items():
                if prob <= 0:
                    continue
                dest_final = dest_key
                if str(dest_key).startswith('cruce_'):
                    spec = tramos_cfg.get(dest_key, {})
                    dest_final = spec.get('ruta_hacia') or spec.get('hasta') or dest_key
                if dest_final == tramo_out:
                    p_raw += float(prob)
            p = p_raw / total_dist
            if p <= 0.0:
                continue
            dt_man = RETARDO_MANIOBRA_S[_tipo_maniobra_geom(cfg, tramo_in, tramo_out)]
            dphi = omega * dt_man
            c0_sal += p * ondas_entrada[tramo_in]['flujo_medio']
            for n in armonicos:
                cn_sal[n] += p * cmath.exp(1j * n * dphi) * ondas_entrada[tramo_in]['cn'][n]

        carriles_out = max(1, int(sim.carriles_activos.get(tramo_out, 1))) if hasattr(sim, 'carriles_activos') else 1
        q_sat_out = q_sat * carriles_out * 0.75
        v_out, x_out = velocidad_y_congestion(c0_sal, verde_rel=None, modo=modo, q_sat=q_sat_out, v_libre=v_libre)
        ondas_salida[tramo_out] = {
            'flujo_medio': c0_sal,
            'cn': cn_sal,
            'velocidad': v_out,
            'congestion': x_out,
            'k': omega / v_out,
            'omega': omega,
            'q_sat_efectiva': q_sat * carriles_out,
        }

    # --- Central: estado de la intersección principal ---
    activas_in = [o for o in ondas_entrada.values() if o['flujo_medio'] > 0]
    cong_central = (
        sum(min(o['congestion'], 1.0) for o in activas_in) / len(activas_in)
        if activas_in else 0.0
    )
    flujo_central = sum(o['flujo_medio'] for o in ondas_entrada.values())
    vel_central = (
        sum(o['velocidad'] * o['flujo_medio'] for o in ondas_entrada.values()) / flujo_central
        if flujo_central > 0 else v_libre
    )

    central = {
        'nombre': 'Cruce Tobalaba',
        'flujo_medio': round(flujo_central, 1),
        'velocidad_kmh': round(vel_central * 3.6, 1),
        'congestion': round(cong_central, 3),
        'los': _los_desde_congestion(cong_central),
    }

    # --- Corredores y nodos adyacentes ---
    corredores = []
    nodos_adyacentes = []
    for street, info in streets.items():
        tramo_in = info['tramo_in']
        tramo_out = info['tramo_out']
        largo = 0.0
        if tramo_in and tramo_in in tramos_cfg:
            largo = float(tramos_cfg[tramo_in].get('largo', 150))
        if tramo_out and tramo_out in tramos_cfg:
            largo = max(largo, float(tramos_cfg[tramo_out].get('largo', 150)))

        angulo = _brazo_de(tramo_out or tramo_in, cfg)

        onda_in = ondas_entrada.get(tramo_in) if tramo_in else None
        onda_out = ondas_salida.get(tramo_out) if tramo_out else None

        # Muestras a lo largo del corredor (entrada: borde -> C; salida: C -> borde)
        muestras_in = []
        if onda_in and largo > 0:
            qs_in = onda_in.get('q_sat_efectiva', q_sat)
            for i in range(17):
                prog = i / 16.0  # 0 = borde, 1 = C
                s = (prog - 1.0) * largo
                flujo_inst, _ = evaluar_onda(onda_in, s, sim.t, armonicos, d_disp, qs_in)
                muestras_in.append([round(prog, 4), round(flujo_inst, 1)])

        muestras_out = []
        if onda_out and largo > 0:
            qs_out = onda_out.get('q_sat_efectiva', q_sat)
            for i in range(17):
                prog = i / 16.0  # 0 = C, 1 = borde
                s = prog * largo
                flujo_inst, _ = evaluar_onda(onda_out, s, sim.t, armonicos, d_disp, qs_out)
                muestras_out.append([round(prog, 4), round(flujo_inst, 1)])

        # Fasor de llegada al nodo adyacente (onda saliente) o al origen (onda entrante)
        magnitud_llegada = 0.0
        offset_ola_verde_s = 0.0
        t_cm_entrada_s = 0.0
        t_pico_in_s = 0.0
        if onda_out and largo > 0:
            _, psi1_llegada = evaluar_onda(
                onda_out, largo, 0.0, armonicos, d_disp, onda_out.get('q_sat_efectiva', q_sat)
            )
            magnitud_llegada = abs(psi1_llegada)
            fase_llegada = math.atan2(psi1_llegada.imag, psi1_llegada.real) % (2 * math.pi)
            offset_ola_verde_s = fase_llegada / omega
        elif onda_in and largo > 0:
            _, psi1_origen = evaluar_onda(
                onda_in, -largo, 0.0, armonicos, d_disp, onda_in.get('q_sat_efectiva', q_sat)
            )
            magnitud_llegada = abs(psi1_origen)
            fase_origen = math.atan2(psi1_origen.imag, psi1_origen.real) % (2 * math.pi)
            offset_ola_verde_s = fase_origen / omega

        if onda_in:
            t_pico_in_s = onda_in['t_pico_s']
            t_cm_entrada_s = (largo / onda_in['velocidad']) + onda_in['dt_fase_s']

        flujo_hacia_C = onda_in['flujo_medio'] if onda_in else 0.0
        flujo_hacia_afuera = onda_out['flujo_medio'] if onda_out else 0.0
        cong_in = onda_in['congestion'] if onda_in else 0.0
        cong_out = onda_out['congestion'] if onda_out else 0.0
        if onda_in and onda_out and flujo_hacia_C > 0 and flujo_hacia_afuera > 0:
            cong_nodo = 0.5 * (min(cong_in, 1.0) + min(cong_out, 1.0))
        elif onda_out and flujo_hacia_afuera > 0:
            cong_nodo = min(cong_out, 1.0)
        else:
            cong_nodo = min(cong_in, 1.0)

        corredores.append({
            'id': street,
            'tramo_in': tramo_in,
            'tramo_out': tramo_out,
            'largo_m': round(largo, 1),
            'angulo_deg': round(math.degrees(angulo), 1),
            'flujo_hacia_C_vh': round(flujo_hacia_C, 1),
            'flujo_hacia_afuera_vh': round(flujo_hacia_afuera, 1),
            'v_hacia_C_kmh': round((onda_in['velocidad'] * 3.6) if onda_in else 0.0, 1),
            'v_hacia_afuera_kmh': round((onda_out['velocidad'] * 3.6) if onda_out else 0.0, 1),
            'congestion_in': round(cong_in, 3),
            'congestion_out': round(cong_out, 3),
            'congestion_nodo': round(cong_nodo, 3),
            'magnitud_llegada': round(magnitud_llegada, 1),
            'offset_ola_verde_s': round(offset_ola_verde_s, 1),
            't_pico_in_s': round(t_pico_in_s, 1),
            't_cm_entrada_s': round(t_cm_entrada_s, 1),
            'muestras_in': muestras_in,
            'muestras_out': muestras_out,
        })

        nodos_adyacentes.append({
            'id': street,
            'tramo_out': tramo_out,
            'tramo_in': tramo_in,
            'angulo_deg': round(math.degrees(angulo), 1),
            'flujo_entrante_vh': round(flujo_hacia_afuera, 1),
            'flujo_hacia_C_vh': round(flujo_hacia_C, 1),
            'v_entrante_kmh': round((onda_out['velocidad'] * 3.6) if onda_out else 0.0, 1),
            'v_hacia_C_kmh': round((onda_in['velocidad'] * 3.6) if onda_in else 0.0, 1),
            'congestion': round(cong_nodo, 3),
            'los': _los_desde_congestion(cong_nodo),
            'magnitud_llegada': round(magnitud_llegada, 1),
            'offset_ola_verde_s': round(offset_ola_verde_s, 1),
            't_pico_in_s': round(t_pico_in_s, 1),
            't_cm_entrada_s': round(t_cm_entrada_s, 1),
        })

    return {
        't': sim.t,
        'ciclo': ciclo,
        'q_sat': q_sat,
        'modo_ajuste': modo,
        'central': central,
        'corredores': corredores,
        'nodos_adyacentes': nodos_adyacentes,
    }


def _los_desde_congestion(x):
    if x < 0.30:
        return 'A'
    if x < 0.45:
        return 'B'
    if x < 0.60:
        return 'C'
    if x < 0.72:
        return 'D'
    if x < 0.82:
        return 'E'
    return 'F'
