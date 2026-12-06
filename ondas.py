"""Modelo de ondas del sistema vial — adaptación del modelo de ondasinter.py.

Recibe el estado actual del simulador (flujos por corredor, colas, velocidades)
y produce una representación aproximada de ondas del sistema vial:
- Ondas entrantes hacia la intersección principal (CRUCE_TOBALABA)
- Ondas salientes desde la intersección principal (superposición vía rutas)
- Estado de las intersecciones adyacentes (congestión, flujo, velocidad, offset ola verde)

El modelo es deliberadamente aproximado: usa la geometría y las rutas del
escenario para clasificar virajes y retardos, y el estado del simulador para
los flujos medios.
"""

import math
import cmath

Q_SAT = 1800.0          # Capacidad de saturación por sentido [veh/h]
V_LIBRE = 13.89         # Velocidad en flujo libre: 50 km/h [m/s]
D_DISP = 0.0018         # Coeficiente de dispersión de pelotones [1/m]
ARMONICOS = (1, 2, 3)    # Armónicos complejos para conformar "bloques" de autos


def velocidad_y_congestion(flujo_vh, q_sat=Q_SAT, v_libre=V_LIBRE):
    """En régimen no saturado, mayor congestión (X = q / q_sat < 0.85)
    aumenta la amplitud/densidad de la onda y reduce moderadamente su velocidad."""
    X = min(flujo_vh / q_sat, 0.85)
    v = v_libre * (1.0 - 0.45 * (X ** 1.3))
    return v, X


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


def construir_ondas(sim, q_sat=Q_SAT, v_libre=V_LIBRE, d_disp=D_DISP, armonicos=ARMONICOS):
    """Construye la representación aproximada de ondas del sistema vial a partir del
    estado actual del simulador.

    Retorna un dict serializable en JSON con:
      - t: segundo de simulación
      - central: estado de la intersección principal
      - corredores: lista por calle con ondas entrantes/salientes y muestras
      - nodos_adyacentes: estado de cada intersección adyacente
    """
    cfg = sim.cfg
    met = sim.metricas()
    por_calle = met.get('por_calle', {})

    # --- Corredores (calles) emparejados por nombre de calle ---
    # Solo calles reales (_in / _out); los tramos-ruta de cruce (cruce_*) no son calles
    # independientes y no deben aparecer como barras en el mapa de ondas.
    streets = {}
    for tramo in cfg['tramos']:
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
    for nodo, sem in sim.semaforos.items():
        sem_principal = sem
        break
    ciclo = float(sem_principal.ciclo) if sem_principal else 72.0
    omega = 2.0 * math.pi / ciclo
    fase_info = _fase_por_tramo(sem_principal) if sem_principal else {}

    # --- Ondas entrantes por corredor ---
    ondas_entrada = {}
    for street, info in streets.items():
        tramo_in = info['tramo_in']
        if not tramo_in or tramo_in not in por_calle:
            continue
        flujo = float(por_calle[tramo_in].get('flujo_sim_veh_h', 0.0))
        inicio, dur_verde, _ = fase_info.get(tramo_in, (0.0, ciclo * 0.4, 0))
        verde_rel = max(0.10, dur_verde / ciclo) if ciclo > 0 else 0.4
        carriles_in = max(1, int(sim.carriles_activos.get(tramo_in, 1))) if hasattr(sim, 'carriles_activos') else 1
        # Capacidad efectiva de acceso semaforizado: s * N_carriles * (g / C)
        q_sat_in = q_sat * carriles_in * verde_rel
        v_in, x_in = velocidad_y_congestion(flujo, q_sat_in, v_libre)

        # Pico del pelotón llega a C aproximadamente a mitad del verde
        t_pico_s = (inicio + dur_verde * 0.5) % ciclo

        c0, cn = coeficientes_onda_compleja(flujo, t_pico_s, verde_rel, omega, armonicos)
        ondas_entrada[tramo_in] = {
            'flujo_medio': c0,
            'cn': cn,
            'velocidad': v_in,
            'congestion': x_in,
            'k': omega / v_in,
            'omega': omega,
            'q_sat_efectiva': q_sat * carriles_in,
        }

    # --- Ondas salientes por corredor (superposición vía rutas, soportando `cruce_*`) ---
    rutas = sim.rutas
    tramos_cfg = cfg.get('tramos', {})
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
            total_dist = sum(max(0.0, float(v)) for v in dist.values())
            if total_dist <= 0.0:
                continue
            # Soporta tanto destino directo (`*_out`) como tramo-ruta (`cruce_{in}_{out}`)
            p_raw = 0.0
            for dest_key, prob_val in dist.items():
                if prob_val <= 0:
                    continue
                if dest_key == tramo_out:
                    p_raw += float(prob_val)
                elif dest_key.startswith('cruce_'):
                    dest_final = tramos_cfg.get(dest_key, {}).get('ruta_hacia') or tramos_cfg.get(dest_key, {}).get('hasta')
                    if dest_final == tramo_out:
                        p_raw += float(prob_val)
            p = p_raw / total_dist
            if p <= 0.0:
                continue
            dt_man = RETARDO_MANIOBRA_S[_tipo_maniobra_geom(cfg, tramo_in, tramo_out)]
            dphi = omega * dt_man
            c0_sal += p * ondas_entrada[tramo_in]['flujo_medio']
            for n in armonicos:
                cn_sal[n] += p * cmath.exp(1j * n * dphi) * ondas_entrada[tramo_in]['cn'][n]

        carriles_out = max(1, int(sim.carriles_activos.get(tramo_out, 1))) if hasattr(sim, 'carriles_activos') else 1
        # Capacidad efectiva de salida urbana hacia intersección adyacente (~75% de saturación)
        q_sat_out = q_sat * carriles_out * 0.75
        v_out, x_out = velocidad_y_congestion(c0_sal, q_sat_out, v_libre)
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
    cong_central = (
        sum(o['congestion'] for o in ondas_entrada.values()) / len(ondas_entrada)
        if ondas_entrada else 0.0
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
        if tramo_in and tramo_in in cfg['tramos']:
            largo = float(cfg['tramos'][tramo_in].get('largo', 150))
        if tramo_out and tramo_out in cfg['tramos']:
            largo = max(largo, float(cfg['tramos'][tramo_out].get('largo', 150)))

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
        if onda_out and largo > 0:
            _, psi1_llegada = evaluar_onda(onda_out, largo, 0.0, armonicos, d_disp, onda_out.get('q_sat_efectiva', q_sat))
            magnitud_llegada = abs(psi1_llegada)
            fase_llegada = math.atan2(psi1_llegada.imag, psi1_llegada.real) % (2 * math.pi)
            offset_ola_verde_s = fase_llegada / omega
        elif onda_in and largo > 0:
            _, psi1_origen = evaluar_onda(onda_in, -largo, 0.0, armonicos, d_disp, onda_in.get('q_sat_efectiva', q_sat))
            magnitud_llegada = abs(psi1_origen)
            fase_origen = math.atan2(psi1_origen.imag, psi1_origen.real) % (2 * math.pi)
            offset_ola_verde_s = fase_origen / omega

        flujo_hacia_C = onda_in['flujo_medio'] if onda_in else 0.0
        flujo_hacia_afuera = onda_out['flujo_medio'] if onda_out else 0.0
        cong_in = onda_in['congestion'] if onda_in else 0.0
        cong_out = onda_out['congestion'] if onda_out else 0.0
        cong_nodo = 0.5 * (cong_in + cong_out) if onda_out else cong_in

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
        })

    return {
        't': sim.t,
        'ciclo': ciclo,
        'q_sat': q_sat,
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
