"""
SIMULADOR DE PARTÍCULAS VIALES — Gemelo Digital de Cruces Urbanos
Hack Infra Futuro 2026 — Track Vialidad / Digital Twins de Movilidad Urbana

Modelo: cada vehículo es una PARTÍCULA con posición continua a lo largo de su
tramo, radio variable según su tamaño y una ruta asignada. Sin colisiones.

Especificaciones implementadas (índice -> función/sección):
  1. Partículas con radio, sin colisiones, actualización adelante->atrás
     -> class Vehiculo, Simulador._mover_tramo()
  2. Línea de detención con semáforo y capacidad finita de la calle de salida
     (el bloqueo/spillback emerge hacia atrás) -> Simulador._puede_cruzar()
  3. Entropía controlada por semilla (0 a 1): varía velocidad deseada, arranque
     en verde y vacilaciones, JAMÁS rompe la distancia de seguridad ni el rojo
     -> Simulador._entropia_*
  4. Rutas probabilísticas configurables con renormalización y reasignación
     en caliente -> Simulador.asignar_ruta(), Simulador.aplicar_cambios()
  5. Métricas por calle: demora promedio, cola máx/promedio, completados
     vs. pendientes -> Simulador.metricas()

Ejecutar el ejemplo incluido (sin archivos externos):
    python simulador_particulas.py
Con escenario JSON y cambios en caliente:
    python simulador_particulas.py --escenario escenario.json --cambios cambio.json
Opciones: --pasos 600 --visual 1 --seed 42
"""

import argparse
import json
import math
import random
import sys
from collections import defaultdict
from dataclasses import dataclass

# ------------------------------------------------------------------ Parámetros físicos por tipo
RADIOS = {"moto": 1.0, "auto": 2.3, "bus": 6.0, "camion": 5.0}
ACEL = {"moto": 2.5, "auto": 2.2, "bus": 1.1, "camion": 0.9}
VMAX_KMH = {"moto": 60, "auto": 55, "bus": 50, "camion": 50}
PROBABILIDAD_TIPO = {"auto": 0.74, "moto": 0.08, "bus": 0.12, "camion": 0.06}
OCUPACION_PASAJEROS = {"auto": 1.4, "moto": 1.1, "bus": 32.0, "camion": 1.2}
DECEL_MAX = 6.0  # Desaceleración máxima confortable/fuerte (m/s²)


def clasificar_los(demora_s: float) -> str:
    """Clasifica Nivel de Servicio (LOS A–F) según demora promedio HCM por vehículo."""
    if demora_s <= 10.0:
        return "A"
    if demora_s <= 20.0:
        return "B"
    if demora_s <= 35.0:
        return "C"
    if demora_s <= 55.0:
        return "D"
    if demora_s <= 80.0:
        return "E"
    return "F"


# ================================================================== VEHÍCULO ============

@dataclass
class Vehiculo:
    """Partícula: posición continua `pos` en metros dentro de su tramo y carril."""
    id: int
    tipo: str
    radio: float
    tramo: str
    pos: float                        # metros desde el inicio del tramo (>= 0)
    vel: float = 0.0                  # m/s
    vmax: float = 15.0                # m/s (velocidad libre base)
    accel: float = 2.2                # m/s²
    ruta: str = ""                    # próximo tramo al salir de este ("" si sale de la red)
    carril: int = 0                   # índice de carril asignado (0..carriles-1)
    origen_tramo: str = ""            # tramo donde ingresó a la red (para O-D)
    ocupacion: float = 1.4            # pasajeros transportados por el vehículo
    tiempo_viaje: float = 0.0         # segundos acumulados en la red
    tiempo_libre: float = 0.0         # segundos equivalentes a velocidad libre
    arranque_pendiente: float = 0.0   # segundos restantes de reacción al ponerse en verde
    esperando_cruce: bool = False     # True mientras estuvo detenido esperando luz verde/espacio
    crossing: dict | None = None      # estado de cruce en conector: {from_pos, to_pos, dist, total_dist, destino}
    completado: bool = False


# ================================================================== SEMÁFORO ============

class Semaforo:
    """Ciclo fijo con fases secuenciales: Verde -> Amarillo -> Todo Rojo (despeje)."""

    def __init__(self, spec: dict):
        ciclo = float(spec.get("ciclo", 60))
        if ciclo <= 0:
            raise ValueError(f"El ciclo del semáforo debe ser > 0 (recibido: {ciclo}).")
        self.fases = [
            {
                **f,
                "ejes_in": list(f.get("ejes_in", [])),
                "dur_verde": max(0.0, float(f.get("dur_verde", 0))),
                "dur_amarillo": max(0.0, float(f.get("dur_amarillo", 2.5))),
                "dur_todo_rojo": max(0.0, float(f.get("dur_todo_rojo", 0.0))),
            }
            for f in spec.get("fases", [])
        ]
        # Preservar enteros limpios cuando la entrada es entera
        for f in self.fases:
            for k in ("dur_verde", "dur_amarillo", "dur_todo_rojo"):
                if f[k].is_integer():
                    f[k] = int(f[k])
        if self.fases:
            suma_fases = sum(
                f["dur_verde"] + f["dur_amarillo"] + f["dur_todo_rojo"]
                for f in self.fases
            )
            if suma_fases > ciclo:
                ciclo = float(suma_fases)
        self.ciclo = int(ciclo) if ciclo.is_integer() else ciclo
        desfase = float(spec.get("desfase", 0))
        self.desfase = int(desfase) if desfase.is_integer() else desfase

    def fase_activa(self, t: float) -> dict:
        """Fuente única de verdad de la fase y estado activo en el instante `t`."""
        tt = (t + self.desfase) % self.ciclo
        acum = 0.0
        for idx, fase in enumerate(self.fases):
            dur_v = fase["dur_verde"]
            dur_a = fase["dur_amarillo"]
            dur_tr = fase.get("dur_todo_rojo", 0)
            etiqueta = fase.get("etiqueta", f"Fase {idx + 1}")

            fin_v = min(self.ciclo, acum + dur_v)
            if dur_v > 0 and acum <= tt < fin_v:
                return {
                    "fase_idx": idx,
                    "estado": "verde",
                    "etiqueta": etiqueta,
                    "restante_s": max(0.0, fin_v - tt),
                    "ejes_in": list(fase["ejes_in"]),
                    "tt": tt,
                }

            inicio_a = acum + dur_v
            fin_a = min(self.ciclo, inicio_a + dur_a)
            if dur_a > 0 and inicio_a <= tt < fin_a:
                return {
                    "fase_idx": idx,
                    "estado": "amarillo",
                    "etiqueta": f"{etiqueta} (Amarillo)",
                    "restante_s": max(0.0, fin_a - tt),
                    "ejes_in": list(fase["ejes_in"]),
                    "tt": tt,
                }

            inicio_tr = inicio_a + dur_a
            fin_tr = min(self.ciclo, inicio_tr + dur_tr)
            if dur_tr > 0 and inicio_tr <= tt < fin_tr:
                return {
                    "fase_idx": idx,
                    "estado": "todo_rojo",
                    "etiqueta": "Despeje (Todo Rojo)",
                    "restante_s": max(0.0, fin_tr - tt),
                    "ejes_in": [],
                    "tt": tt,
                }

            acum += dur_v + dur_a + dur_tr
            if acum >= self.ciclo:
                break

        return {
            "fase_idx": -1,
            "estado": "todo_rojo",
            "etiqueta": "Todo Rojo",
            "restante_s": max(0.0, self.ciclo - tt),
            "ejes_in": [],
            "tt": tt,
        }

    def en_verde(self, t: float, tramo_in: str) -> bool:
        """Evalúa si el eje tiene luz verde en el instante `t`."""
        info = self.fase_activa(t)
        return info["estado"] == "verde" and tramo_in in info["ejes_in"]

    def en_amarillo(self, t: float, tramo_in: str) -> bool:
        """Evalúa si el eje está en fase amarilla (transición verde→rojo)."""
        info = self.fase_activa(t)
        return info["estado"] == "amarillo" and tramo_in in info["ejes_in"]

    def estado(self, t: float, tramo_in: str) -> str:
        """Devuelve 'verde', 'amarillo' o 'rojo' para el eje."""
        info = self.fase_activa(t)
        if tramo_in in info["ejes_in"]:
            if info["estado"] == "verde":
                return "verde"
            if info["estado"] == "amarillo":
                return "amarillo"
        return "rojo"


# ================================================================== SIMULADOR ===========

class Simulador:
    """
    Red = tramos dirigidos multi-carril + nodos con semáforos. Cada carril es una
    cola ordenada por posición libre de colisiones físicas.
    """

    def __init__(self, config: dict, seed: int = 42):
        self.cfg = json.loads(json.dumps(config))   # copia profunda editable
        self.rng = random.Random(seed)              # entropía de conducción y ruteo interno
        self.rng_demanda = random.Random(seed + 10007)  # CRN: demanda idéntica bajo misma seed
        dt_val = float(self.cfg.get("dt", 1))
        if dt_val <= 0:
            raise ValueError(f"dt debe ser > 0 (recibido: {dt_val}).")
        self.dt = int(dt_val) if dt_val.is_integer() else dt_val
        self.margen = float(self.cfg.get("margen_seguridad", 2.5))   # m extra entre partículas
        self.entropia = min(1.0, max(0.0, float(self.cfg.get("entropia", 0.2))))
        raw_probs = self.cfg.get("probabilidad_tipo")
        if isinstance(raw_probs, dict):
            pesos_init = {
                t: max(0.0, float(raw_probs.get(t, 0.0)))
                for t in RADIOS
            }
            suma_init = sum(pesos_init.values())
            self.probabilidad_tipo: dict[str, float] = (
                {t: round(w / suma_init, 4) for t, w in pesos_init.items()}
                if suma_init > 0
                else dict(PROBABILIDAD_TIPO)
            )
        else:
            self.probabilidad_tipo: dict[str, float] = dict(PROBABILIDAD_TIPO)

        # --- Red -----------------------------------------------------------
        self.semaforos = {
            n: Semaforo(s) for n, s in self.cfg.get("semaforos", {}).items()
        }
        self.tramos = self.cfg["tramos"]              # id -> {largo, vel_kmh, carriles, ...}
        self.entradas = self.cfg["entradas"]          # id de tramo -> tasa veh/h
        # Rutas: tramo_in -> {tramo_out: probabilidad (popularidad de la ruta)}
        self.rutas = {k: dict(v) for k, v in self.cfg["rutas"].items()}
        # Recordamos qué tramos son internos (tenían rutas de salida en la topología)
        # para distinguir salidas exteriores reales de accesos con todas sus rutas prohibidas.
        self._tramos_con_rutas_origen: set[str] = {
            k for k, dist in self.cfg.get("rutas", {}).items() if dist
        }
        # Carriles, sentidos y capacidad finita multi-carril por tramo
        self.carriles_totales = {
            t: max(1, int(s.get("carriles", 1)))
            for t, s in self.tramos.items()
        }
        self.carriles_activos = {
            t: max(0, min(self.carriles_totales[t], int(s.get("carriles_activos", self.carriles_totales[t]))))
            for t, s in self.tramos.items()
        }
        self.sentidos = {
            t: ("invertido" if s.get("sentido") == "invertido" else "normal")
            for t, s in self.tramos.items()
        }
        self.ocupacion_por_carril = {
            t: float(s.get("ocupacion_maxima", s["largo"]))
            for t, s in self.tramos.items()
        }
        self.ocupacion_maxima = {
            t: self.ocupacion_por_carril[t] * self.carriles_activos[t]
            for t in self.tramos
        }

        # --- Estado --------------------------------------------------------
        self.t = 0 if isinstance(self.dt, int) else 0.0
        self.vehiculos: list[Vehiculo] = []
        self.next_id = 0
        self.completados = 0
        self.eliminados_corte = 0
        self.tiempo_viaje_completados = 0.0
        self.demora_completados = 0.0

        # Acumuladores por persona, por tipo, O-D y conteos de entrada
        self.personas_completadas = 0.0
        self.tiempo_viaje_personas_completadas = 0.0
        self.demora_personas_completadas = 0.0
        self.ingresos_por_tramo = defaultdict(int)
        self._llegadas_tramo = defaultdict(list)  # tramo -> [t de llegada]
        self.rechazados_entrada = defaultdict(int)
        self.rechazados_ultimo_paso = defaultdict(int)
        self.od_tiempos: dict[str, list[float]] = defaultdict(list)
        self.por_tipo_completados = defaultdict(int)
        self.por_tipo_tiempo = defaultdict(float)
        self.por_tipo_demora = defaultdict(float)

        # Métricas por tramo (especificación 5)
        self.cola_max = defaultdict(float)
        self.cola_suma = defaultdict(float)
        self.cola_muestras = defaultdict(int)

    # ---------------------------------------------------------- helpers red

    def vehiculos_en(self, tramo: str) -> list[Vehiculo]:
        return sorted(
            (v for v in self.vehiculos if v.tramo == tramo),
            key=lambda v: (
                -(v.pos + (float(v.crossing["dist"]) if v.crossing is not None else 0.0)),
                v.id,
            ),   # adelante (mayor pos efectiva, incluyendo conector) primero; desempate FIFO
        )

    def _es_tramo_ruta_cruce(self, tramo: str) -> bool:
        """Indica si el tramo es un tramo-ruta de cruce (intersección como ruta real)."""
        spec = self.tramos.get(tramo, {})
        return bool(spec.get("ruta_de"))

    def _destino_final_cruce(self, tramo: str) -> str:
        """Devuelve el tramo de salida asociado a un tramo-ruta de cruce."""
        spec = self.tramos.get(tramo, {})
        return str(spec.get("ruta_hacia") or spec.get("hasta") or "")

    def _tramo_disponible_como_destino(self, tramo: str) -> bool:
        if (
            tramo not in self.tramos
            or self.carriles_activos.get(tramo, 0) <= 0
            or self.sentidos.get(tramo, "normal") != "normal"
        ):
            return False
        if self._es_tramo_ruta_cruce(tramo):
            salida = self._destino_final_cruce(tramo)
            if not salida or salida not in self.tramos:
                return False
            return (
                self.carriles_activos.get(salida, 0) > 0
                and self.sentidos.get(salida, "normal") == "normal"
            )
        return True

    def _elegir_carril(
        self,
        tramo: str,
        radio: float,
        carril_preferido: int | None = None,
    ) -> int | None:
        """Elige el mejor carril abierto en `tramo` con despeje físico en `pos = 0`."""
        n_act = self.carriles_activos.get(tramo, 0)
        if n_act <= 0 or tramo not in self.tramos:
            return None
        en_tramo = [v for v in self.vehiculos_en(tramo) if v.crossing is None]
        en_cruce = [
            o for o in self.vehiculos
            if o.crossing is not None and o.crossing.get("destino") == tramo
        ]
        largo = float(self.tramos[tramo]["largo"])
        candidatos: list[tuple[int, int, float, int]] = []
        pref_clamped = (
            max(0, min(n_act - 1, int(carril_preferido)))
            if carril_preferido is not None
            else None
        )
        for c in range(n_act):
            en_c = [v for v in en_tramo if v.carril == c]
            bloqueo_cruce = False
            for o in en_cruce:
                if int(o.crossing.get("carril_destino", 0)) == c:
                    dist_rest = float(o.crossing["total_dist"]) - float(o.crossing["dist"])
                    if dist_rest < radio + o.radio + self.margen:
                        bloqueo_cruce = True
                        break
            if bloqueo_cruce:
                continue
            if en_c:
                ultima = en_c[-1]
                clearance = ultima.pos - (radio + ultima.radio + self.margen)
            else:
                clearance = largo
            if clearance >= 0.0:
                if pref_clamped is not None and c == pref_clamped:
                    return c
                pref_pen = 0 if (pref_clamped is None or c == pref_clamped) else abs(c - pref_clamped)
                candidatos.append((len(en_c), pref_pen, -clearance, c))
        if not candidatos:
            return None
        candidatos.sort()
        return candidatos[0][3]

    def cola_metros(self, tramo: str) -> float:
        """Largo real máximo de cola (m) entre los carriles del tramo."""
        if tramo not in self.tramos:
            return 0.0
        vs = [v for v in self.vehiculos_en(tramo) if v.crossing is None]
        if not vs:
            return 0.0

        largo_tramo = float(self.tramos[tramo]["largo"])
        por_carril: dict[int, list[Vehiculo]] = defaultdict(list)
        for v in vs:
            por_carril[v.carril].append(v)

        cola_max_tramo = 0.0
        for lista_c in por_carril.values():
            primero = lista_c[0]
            if primero.vel > 0.5 or (largo_tramo - primero.pos) > 15.0:
                continue
            ultimo_cola = primero
            for idx in range(1, len(lista_c)):
                cand = lista_c[idx]
                if cand.vel > 0.5:
                    break
                brecha = ultimo_cola.pos - cand.pos - ultimo_cola.radio - cand.radio
                if brecha > 12.0:
                    break
                ultimo_cola = cand
            extremo_trasero = max(0.0, ultimo_cola.pos - ultimo_cola.radio)
            cola_c = min(largo_tramo, max(0.0, largo_tramo - extremo_trasero))
            if cola_c > cola_max_tramo:
                cola_max_tramo = cola_c
        return cola_max_tramo

    def _es_tramo_salida_exterior(self, tramo: str) -> bool:
        """Indica si el extremo final de `tramo` descarga fuera de la red modelada."""
        if tramo in self._tramos_con_rutas_origen:
            return False
        if self._es_tramo_ruta_cruce(tramo):
            return False
        nodo_hasta = self.tramos.get(tramo, {}).get("hasta")
        if nodo_hasta in self.semaforos:
            return False
        return tramo not in self.rutas

    # ---------------------------------------------------------- 4. rutas ----

    def asignar_ruta(self, v: Vehiculo):
        """Sortea la próxima calle según las probabilidades (popularidad),
        renormalizando por si una ruta fue prohibida, cerrada o agregada en caliente.
        """
        opciones = self.rutas.get(v.tramo, {})
        opciones = {
            o: p for o, p in opciones.items()
            if p > 0 and self._tramo_disponible_como_destino(o)
        }
        if not opciones:
            v.ruta = ""
            return
        total = sum(opciones.values())
        r = self.rng.random() * total
        acc = 0.0
        for tramo_out, p in opciones.items():
            acc += p
            if r <= acc:
                v.ruta = tramo_out
                return
        v.ruta = next(iter(opciones))

    def reasignar_rutas_prohibidas(self):
        """Si un cambio en caliente prohibió o cerró la ruta de un vehículo que aún no
        cruza, se le asigna una alternativa válida sin alterar tramos de salida.
        """
        for v in self.vehiculos:
            if v.crossing is not None or self._es_tramo_salida_exterior(v.tramo):
                continue
            ops = self.rutas.get(v.tramo, {})
            ruta_invalida = (
                (not v.ruta)
                or (v.ruta not in ops)
                or (ops.get(v.ruta, 0) <= 0)
                or (not self._tramo_disponible_como_destino(v.ruta))
            )
            if ruta_invalida:
                self.asignar_ruta(v)

    # ---------------------------------------------------------- 3. entropía

    def _entropia_vmax(self, base: float) -> float:
        """Variación de velocidad deseada: ±15% a entropía máxima."""
        factor = 1.0 + self.entropia * 0.15 * self.rng.uniform(-1, 1)
        return max(2.0, base * factor)

    def _entropia_arranque(self) -> float:
        """Retardo de reacción al ponerse en verde: 0 a 3 s a entropía máxima."""
        if self.rng.random() < self.entropia * 0.5:
            return 0.1
        return 0.0

    def _entropia_vacilacion(self) -> bool:
        """Vacilación: frenar un instante sin causa física."""
        return self.rng.random() < self.entropia * 0.02

    # ---------------------------------------------------------- 2. cruces --

    def _puede_cruzar(self, v: Vehiculo) -> bool:
        """¿Puede el vehículo pasar la línea de detención al tramo `v.ruta`?
        Requiere siempre: tramo abierto, luz verde/amarillo alcanzable (si hay semáforo),
        ruta habilitada y espacio en la salida.
        """
        if self.carriles_activos.get(v.tramo, 1) <= 0:
            return False

        # Si ya está dentro de un tramo-ruta de cruce, no vuelve a evaluar semáforo:
        # solo verifica que la salida final siga disponible y con carril libre en pos=0.
        if self._es_tramo_ruta_cruce(v.tramo):
            destino = v.ruta or self._destino_final_cruce(v.tramo)
            if not destino or not self._tramo_disponible_como_destino(destino):
                return False
            return self._elegir_carril(destino, v.radio, carril_preferido=v.carril) is not None

        nodo = self.tramos[v.tramo].get("hasta")
        sem = self.semaforos.get(nodo)
        if sem:
            estado = sem.estado(self.t, v.tramo)
            if estado == "rojo":
                return False
            if estado == "amarillo":
                # En amarillo: permite cruzar si el vehículo alcanza la línea antes
                # de que termine la fase amarilla (evita frenazos bruscos en el cruce).
                largo = float(self.tramos[v.tramo]["largo"])
                dist_linea = max(0.0, largo - v.pos)
                info = sem.fase_activa(self.t)
                restante = float(info.get("restante_s", 0.0))
                if v.vel > 0.1:
                    tiempo_llegada = dist_linea / v.vel
                else:
                    tiempo_llegada = 0.0 if dist_linea <= 2.5 else 999.0
                if tiempo_llegada > restante:
                    return False

        # Si es un tramo de salida exterior de la red, puede abandonar el sistema
        if self._es_tramo_salida_exterior(v.tramo):
            return True

        # Si es un acceso interno pero aún no tiene ruta válida (o su destino fue cerrado),
        # reasignar o esperar; NO puede cruzar ni desaparecer del sistema.
        if not v.ruta or not self._tramo_disponible_como_destino(v.ruta):
            self.asignar_ruta(v)
        destino = self.tramos.get(v.ruta)
        if not v.ruta or destino is None or not self._tramo_disponible_como_destino(v.ruta):
            return False

        # Intersección modelada como tramo-ruta real (`cruce_{entrada}_{salida}`)
        if self._es_tramo_ruta_cruce(v.ruta):
            destino_output = self._destino_final_cruce(v.ruta)
            if not destino_output or not self._tramo_disponible_como_destino(destino_output):
                return False
            en_destino_output = self.vehiculos_en(destino_output)
            en_rutas_hacia_dest = [
                o for o in self.vehiculos
                if (
                    self._es_tramo_ruta_cruce(o.tramo)
                    and self._destino_final_cruce(o.tramo) == destino_output
                ) or (
                    o.crossing is not None and o.crossing.get("destino") == destino_output
                )
            ]
            ocup = sum(o.radio * 2 + self.margen for o in en_destino_output + en_rutas_hacia_dest)
            entra = v.radio * 2 + self.margen
            if ocup + entra > self.ocupacion_maxima[destino_output]:
                return False   # calle de salida llena: el bloqueo (spillback) se propaga atrás
            return self._elegir_carril(v.ruta, v.radio, carril_preferido=v.carril) is not None

        # Capacidad finita para topología directa sin tramo-ruta de cruce (p. ej. EJEMPLO)
        en_destino = self.vehiculos_en(v.ruta)
        en_destino_cruce = [
            o for o in self.vehiculos
            if o.crossing and o.crossing.get("destino") == v.ruta
        ]
        ocup = sum(o.radio * 2 + self.margen for o in en_destino + en_destino_cruce)
        entra = v.radio * 2 + self.margen
        if ocup + entra > self.ocupacion_maxima[v.ruta]:
            return False   # calle de salida llena: el bloqueo (spillback) se propaga atrás

        # Debe existir al menos un carril abierto con despeje en pos=0
        return self._elegir_carril(v.ruta, v.radio, carril_preferido=v.carril) is not None

    # ---------------------------------------------------------- 1. mover ----

    @staticmethod
    def _vel_frenado_suave(
        distancia_disponible: float,
        dt: float,
        vel_objetivo_final: float = 0.0,
    ) -> float:
        """Velocidad segura en tiempo discreto (modelo cinemático de Gipps) para alcanzar
        `vel_objetivo_final` en `distancia_disponible` sin superar la desaceleración `DECEL_MAX`.
        """
        if distancia_disponible <= 0.0:
            return vel_objetivo_final
        b_dt = DECEL_MAX * dt
        radicando = (b_dt ** 2) + (vel_objetivo_final ** 2) + 2.0 * DECEL_MAX * distancia_disponible
        return max(0.0, -b_dt + math.sqrt(max(0.0, radicando)))

    def _mover_tramo(self, tramo: str, movidos_este_paso: set[int]):
        """Actualiza UN tramo multi-carril de adelante hacia atrás.
        - Ignora vehículos que ya cruzaron desde otro tramo en este mismo `paso()`.
        - Usa como líder al vehículo inmediatamente delante en el MISMO carril.
        """
        vs = self.vehiculos_en(tramo)          # ordenadas de adelante a atrás
        largo = float(self.tramos[tramo]["largo"])
        vel_libre = float(self.tramos[tramo].get("vel_kmh", 50)) / 3.6
        tramo_cerrado = self.carriles_activos.get(tramo, 1) <= 0
        es_ruta_cruce = self._es_tramo_ruta_cruce(tramo)

        lider_por_carril: dict[int, Vehiculo] = {}
        dt_seguro = max(self.dt, 0.001)

        for v in vs:
            if v.id in movidos_este_paso:
                # Entró a este tramo en este mismo tick desde aguas arriba: ya consumió su paso,
                # pero sí ocupa espacio físico para quienes vengan detrás en este carril.
                lider_por_carril[v.carril] = v
                continue

            # Si el vehículo está en estado de cruce (conector virtual para topologías sin cruce_*),
            # acelera normalmente (2.5–3.0 m/s²) sin restricción v.vel < 0.5 hasta su velocidad de cruce.
            if v.crossing is not None:
                movidos_este_paso.add(v.id)
                v.tiempo_viaje += self.dt
                v.tiempo_libre += self.dt * min(1.0, v.vel / max(vel_libre, 0.1))

                vel_objetivo_cruce = min(max(6.0, min(v.vmax, vel_libre)), 8.0)
                accel_cruce = min(max(v.accel, 2.5), 3.0)
                if v.vel < vel_objetivo_cruce:
                    v.vel = min(vel_objetivo_cruce, v.vel + accel_cruce * dt_seguro)
                else:
                    v.vel = max(vel_objetivo_cruce, v.vel - DECEL_MAX * dt_seguro)

                v.crossing["dist"] += v.vel * dt_seguro
                if v.crossing["dist"] >= v.crossing["total_dist"]:
                    destino = v.crossing["destino"]
                    exceso_cruce = max(0.0, float(v.crossing["dist"]) - float(v.crossing["total_dist"]))
                    if destino in self.tramos:
                        if not self._tramo_disponible_como_destino(destino):
                            v.crossing["dist"] = float(v.crossing["total_dist"])
                            v.vel = 0.0
                            lider_por_carril[v.carril] = v
                            continue

                        c_pref = int(v.crossing.get("carril_destino", 0))
                        n_dest_act = self.carriles_activos.get(destino, 1)
                        c_dest: int | None = None
                        if 0 <= c_pref < n_dest_act:
                            en_pref = [
                                o for o in self.vehiculos_en(destino)
                                if o.crossing is None and o.carril == c_pref
                            ]
                            if not en_pref or en_pref[-1].pos >= v.radio + en_pref[-1].radio + self.margen:
                                c_dest = c_pref
                        if c_dest is None:
                            c_dest = self._elegir_carril(destino, v.radio, carril_preferido=c_pref)

                        if c_dest is None:
                            # Espera en el extremo del conector hasta que algún carril destino libere pos=0
                            v.crossing["dist"] = float(v.crossing["total_dist"])
                            v.vel = 0.0
                            lider_por_carril[v.carril] = v
                            continue

                        en_dest_c = [
                            o for o in self.vehiculos_en(destino)
                            if o.crossing is None and o.carril == c_dest
                        ]
                        largo_dest = float(self.tramos[destino]["largo"])
                        pos_entrada = min(exceso_cruce, largo_dest * 0.25)
                        if en_dest_c:
                            ultima = en_dest_c[-1]
                            tope = max(0.0, ultima.pos - v.radio - ultima.radio - self.margen)
                            pos_entrada = min(pos_entrada, tope)
                        v.crossing = None
                        v.tramo = destino
                        self._llegadas_tramo[destino].append(self.t)
                        v.carril = c_dest
                        v.pos = max(0.0, pos_entrada)
                        v.vel = min(v.vel, 8.0)
                        self.asignar_ruta(v)
                    else:
                        v.crossing = None
                        v.completado = True
                        self.eliminados_corte += 1
                        self.vehiculos.remove(v)
                else:
                    # Sigue avanzando en el conector: actúa como líder con posición efectiva largo + dist
                    lider_por_carril[v.carril] = v
                continue

            movidos_este_paso.add(v.id)
            v.tiempo_viaje += self.dt
            v.tiempo_libre += self.dt * min(1.0, v.vel / max(vel_libre, 0.1))
            vmax_i = self._entropia_vmax(v.vmax)

            if es_ruta_cruce:
                # Dentro del tramo-ruta de cruce: objetivo de velocidad de cruce (>= 6.0 m/s o vel_libre)
                objetivo = min(vel_libre, max(6.0, min(vmax_i, vel_libre)))
            else:
                objetivo = vmax_i
            lider = lider_por_carril.get(v.carril)

            # (a) Seguimiento vehicular contra `lider` en su carril (posición efectiva si cruza el conector)
            if lider is not None:
                lider_pos = (
                    largo + float(lider.crossing["dist"])
                    if lider.crossing is not None
                    else lider.pos
                )
                gap = lider_pos - v.pos - v.radio - lider.radio - self.margen
                vel_seg = self._vel_frenado_suave(max(0.0, gap), self.dt, vel_objetivo_final=lider.vel)
                objetivo = min(objetivo, max(0.0, vel_seg))

            # (a2) Seguimiento continuo a través de la frontera hacia el tramo-ruta de cruce
            # o desde el tramo-ruta hacia la calle de salida (posición efectiva = largo + lider_sig.pos)
            if not es_ruta_cruce and not self._es_tramo_salida_exterior(tramo):
                ruta_destino = v.ruta
                if ruta_destino and self._es_tramo_ruta_cruce(ruta_destino):
                    n_cruce = max(1, self.carriles_activos.get(ruta_destino, 1))
                    c_target = min(v.carril, n_cruce - 1)
                    en_ruta_c = [
                        o for o in self.vehiculos_en(ruta_destino)
                        if o.crossing is None and o.carril == c_target
                    ]
                    if en_ruta_c:
                        lider_cruce = en_ruta_c[-1]  # el más cercano a la entrada del tramo-ruta
                        lider_pos_efectiva = largo + lider_cruce.pos
                        gap = lider_pos_efectiva - v.pos - v.radio - lider_cruce.radio - self.margen
                        vel_seg = self._vel_frenado_suave(max(0.0, gap), self.dt, vel_objetivo_final=lider_cruce.vel)
                        objetivo = min(objetivo, max(0.0, vel_seg))
            elif es_ruta_cruce:
                salida_dest = v.ruta or self._destino_final_cruce(tramo)
                if salida_dest and salida_dest in self.tramos:
                    n_sal = max(1, self.carriles_activos.get(salida_dest, 1))
                    c_target = min(v.carril, n_sal - 1)
                    en_sal_c = [
                        o for o in self.vehiculos_en(salida_dest)
                        if o.crossing is None and o.carril == c_target
                    ]
                    if en_sal_c:
                        lider_sal = en_sal_c[-1]
                        lider_pos_efectiva = largo + lider_sal.pos
                        gap = lider_pos_efectiva - v.pos - v.radio - lider_sal.radio - self.margen
                        vel_seg = self._vel_frenado_suave(max(0.0, gap), self.dt, vel_objetivo_final=lider_sal.vel)
                        objetivo = min(objetivo, max(0.0, vel_seg))

            # (b) Línea de detención o tramo cerrado con anticipación cinemática (Gipps)
            # Los tramos-ruta de cruce NO tienen semáforo propio (solo frenan si la salida fue cerrada).
            dist_linea = max(0.0, largo - v.pos)
            if es_ruta_cruce:
                cerca_linea = False
                salida_dest = v.ruta or self._destino_final_cruce(tramo)
                puede_pasar = bool(salida_dest and self._tramo_disponible_como_destino(salida_dest))
                if not puede_pasar:
                    objetivo = min(objetivo, self._vel_frenado_suave(dist_linea, self.dt, 0.0))
                    if dist_linea <= 0.3:
                        objetivo = 0.0
            else:
                dist_anticipa = (v.vel ** 2) / (2.0 * DECEL_MAX) + v.vel * self.dt + 4.0
                cerca_linea = dist_linea <= max(6.0, dist_anticipa)

                puede_pasar = not tramo_cerrado
                if tramo_cerrado:
                    objetivo = min(objetivo, self._vel_frenado_suave(dist_linea, self.dt, 0.0))
                    if dist_linea <= 0.3:
                        objetivo = 0.0
                elif cerca_linea:
                    if not v.ruta and not self._es_tramo_salida_exterior(tramo):
                        self.asignar_ruta(v)
                    puede_pasar = self._puede_cruzar(v)
                    if not puede_pasar:
                        objetivo = min(objetivo, self._vel_frenado_suave(dist_linea, self.dt, 0.0))
                        if dist_linea <= 0.3:
                            objetivo = 0.0
                    else:
                        objetivo = min(objetivo, vel_libre)

            # (c) Entropía: retardo de reacción al ponerse en verde (aplicado ANTES de arrancar)
            if not es_ruta_cruce:
                if cerca_linea and not puede_pasar and v.vel < 0.5 and dist_linea <= 4.0:
                    v.esperando_cruce = True

                if v.esperando_cruce and puede_pasar:
                    v.esperando_cruce = False
                    v.arranque_pendiente = self._entropia_arranque()

                if v.arranque_pendiente > 0.0 and objetivo > 0.0:
                    v.arranque_pendiente = max(0.0, v.arranque_pendiente - self.dt)
                    objetivo = 0.0

                if self._entropia_vacilacion() and v.vel > 1.0:
                    objetivo = min(objetivo, vmax_i * 0.4)

            # --- Integración con aceleración y frenado acotados
            # En tramo-ruta de cruce acelera entre 2.5 y 3.0 m/s² sin restricción v.vel < 0.5;
            # en calles normales respeta la aceleración física de cada tipo de vehículo (auto vs bus).
            if es_ruta_cruce:
                accel_efectiva = min(max(v.accel, 2.5), 3.0)
            else:
                accel_efectiva = v.accel
            if objetivo > v.vel:
                v.vel = min(objetivo, v.vel + accel_efectiva * dt_seguro)
            else:
                v.vel = max(0.0, max(objetivo, v.vel - DECEL_MAX * dt_seguro))

            nueva_pos = max(0.0, v.pos + v.vel * dt_seguro)

            # --- Clamp anti-solapamiento contra `lider` del carril (con posición efectiva en conector)
            if lider is not None:
                lider_pos = (
                    largo + float(lider.crossing["dist"])
                    if lider.crossing is not None
                    else lider.pos
                )
                max_pos_permitida = max(0.0, lider_pos - v.radio - lider.radio - self.margen)
                if nueva_pos > max_pos_permitida:
                    nueva_pos = max(v.pos, max_pos_permitida)
                    v.vel = min(v.vel, lider.vel)

            v.pos = nueva_pos

            # --- Cruce efectivo de la línea de detención / fin de tramo-ruta
            if v.pos >= largo:
                if self._puede_cruzar(v):
                    exceso = max(0.0, v.pos - largo)
                    self._cruzar(v, exceso_pos=exceso)
                else:
                    v.pos = largo
                    v.vel = 0.0

            # Solo si el vehículo permaneció en este tramo pasa a ser el líder de su carril
            if (not v.completado) and v.tramo == tramo:
                lider_por_carril[v.carril] = v

        # Métricas de cola del tramo tras actualizar sus vehículos
        if not es_ruta_cruce:
            cola = self.cola_metros(tramo)
            self.cola_max[tramo] = max(self.cola_max[tramo], cola)
            self.cola_suma[tramo] += cola
            self.cola_muestras[tramo] += 1

    def _cruzar(self, v: Vehiculo, exceso_pos: float = 0.0):
        """Traslada el vehículo al tramo-ruta de cruce, a la salida o al conector virtual,
        o lo retira contabilizando métricas al abandonar la red.
        """
        v.arranque_pendiente = 0.0
        v.esperando_cruce = False

        if self._es_tramo_salida_exterior(v.tramo):
            dem = max(0.0, v.tiempo_viaje - v.tiempo_libre)
            v.completado = True
            self.completados += 1
            self.tiempo_viaje_completados += v.tiempo_viaje
            self.demora_completados += dem

            self.personas_completadas += v.ocupacion
            self.tiempo_viaje_personas_completadas += v.tiempo_viaje * v.ocupacion
            self.demora_personas_completadas += dem * v.ocupacion
            self.por_tipo_completados[v.tipo] += 1
            self.por_tipo_tiempo[v.tipo] += v.tiempo_viaje
            self.por_tipo_demora[v.tipo] += dem
            if v.origen_tramo:
                self.od_tiempos[f"{v.origen_tramo}->{v.tramo}"].append(v.tiempo_viaje)

            self.vehiculos.remove(v)
            return

        destino = v.ruta or (self._destino_final_cruce(v.tramo) if self._es_tramo_ruta_cruce(v.tramo) else "")
        if not destino or destino not in self.tramos:
            v.pos = float(self.tramos[v.tramo]["largo"])
            v.vel = 0.0
            return

        # Caso 1: Entrada -> tramo-ruta real de cruce (`cruce_*`) o tramo-ruta -> calle de salida
        if self._es_tramo_ruta_cruce(destino) or self._es_tramo_ruta_cruce(v.tramo):
            c_dest = self._elegir_carril(destino, v.radio, carril_preferido=v.carril)
            if c_dest is None:
                v.pos = float(self.tramos[v.tramo]["largo"])
                v.vel = 0.0
                return
            en_dest_c = [
                o for o in self.vehiculos_en(destino)
                if o.crossing is None and o.carril == c_dest
            ]
            largo_dest = float(self.tramos[destino]["largo"])
            vel_dest = float(self.tramos[destino].get("vel_kmh", 50)) / 3.6
            pos_entrada = min(max(0.0, float(exceso_pos)), largo_dest * 0.45)
            if en_dest_c:
                ultima = en_dest_c[-1]
                tope = max(0.0, ultima.pos - v.radio - ultima.radio - self.margen)
                pos_entrada = min(pos_entrada, tope)
            v.tramo = destino
            v.carril = c_dest
            v.pos = max(0.0, pos_entrada)
            v.vel = min(v.vel, vel_dest)
            self.asignar_ruta(v)
            return

        # Caso 2: Topología directa sin `cruce_*` (p. ej. EJEMPLO) -> conector virtual continuo
        largo_actual = float(self.tramos[v.tramo]["largo"])
        largo_cruce = 20.0
        carril_dest = self._elegir_carril(destino, v.radio, carril_preferido=v.carril)
        if carril_dest is None:
            carril_dest = 0
        v.pos = largo_actual
        v.crossing = {
            "from_pos": largo_actual,
            "to_pos": 0.0,
            "dist": min(max(0.0, exceso_pos), largo_cruce - 0.1),
            "total_dist": largo_cruce,
            "destino": destino,
            "carril_destino": carril_dest,
        }
        v.vel = min(v.vel, 8.0)   # velocidad realista al ingresar al conector de cruce

    # ---------------------------------------------------------- demanda ----

    def _muestrear_poisson(self, lam: float, rng: random.Random | None = None) -> int:
        """Muestreo exacto de Poisson(lam) usando `rng` (algoritmo de Knuth)."""
        gen = rng or self.rng
        if lam <= 0.0:
            return 0
        if lam > 30.0:
            # Aproximación normal segura para tasas extremas
            return max(0, int(round(gen.gauss(lam, math.sqrt(lam)))))
        limite = math.exp(-lam)
        k = 0
        p = 1.0
        while p > limite:
            k += 1
            p *= gen.random()
        return k - 1

    def _generar(self):
        """Llegadas Poisson por tramo de entrada respetando carriles abiertos y despeje en `pos = 0`."""
        self.rechazados_ultimo_paso.clear()
        tipos_validos = [t for t, w in self.probabilidad_tipo.items() if w > 0 and t in RADIOS]
        if not tipos_validos:
            tipos_validos = ["auto"]
            pesos_tipos = [1.0]
        else:
            pesos_tipos = [self.probabilidad_tipo[t] for t in tipos_validos]

        for tramo, tasa in self.entradas.items():
            if tramo not in self.tramos or tasa <= 0:
                continue
            if self.carriles_activos.get(tramo, 0) <= 0 or self.sentidos.get(tramo, "normal") != "normal":
                continue
            lam = (float(tasa) / 3600.0) * self.dt
            n_intentos = self._muestrear_poisson(lam, rng=self.rng_demanda)
            if n_intentos <= 0:
                continue

            en_tramo = self.vehiculos_en(tramo)
            espacio = sum(o.radio * 2 + self.margen for o in en_tramo)
            bloqueado_boca = False

            for _ in range(n_intentos):
                # CRN estricto: consumir siempre el mismo sorteo de tipo por intento
                tipo = self.rng_demanda.choices(tipos_validos, weights=pesos_tipos)[0]
                if bloqueado_boca:
                    self.rechazados_entrada[tramo] += 1
                    self.rechazados_ultimo_paso[tramo] += 1
                    continue
                r = RADIOS[tipo]

                # 1) Capacidad total del tramo
                if espacio + r * 2 + self.margen > self.ocupacion_maxima[tramo]:
                    self.rechazados_entrada[tramo] += 1
                    self.rechazados_ultimo_paso[tramo] += 1
                    bloqueado_boca = True
                    continue

                # 2) Carril abierto con despeje físico en pos = 0.0
                carril = self._elegir_carril(tramo, r)
                if carril is None:
                    self.rechazados_entrada[tramo] += 1
                    self.rechazados_ultimo_paso[tramo] += 1
                    bloqueado_boca = True
                    continue

                v = Vehiculo(
                    id=self.next_id,
                    tipo=tipo,
                    radio=r,
                    tramo=tramo,
                    pos=0.0,
                    vel=min(VMAX_KMH[tipo] / 3.6, float(self.tramos[tramo].get("vel_kmh", 50)) / 3.6 * 0.6),
                    vmax=VMAX_KMH[tipo] / 3.6,
                    accel=ACEL[tipo],
                    carril=carril,
                    origen_tramo=tramo,
                    ocupacion=OCUPACION_PASAJEROS[tipo],
                )
                self.next_id += 1
                self.ingresos_por_tramo[tramo] += 1
                self._llegadas_tramo[tramo].append(self.t)
                self.asignar_ruta(v)
                self.vehiculos.append(v)
                espacio += r * 2 + self.margen

    # ---------------------------------------------------------- bucle ------

    def _orden_tramos_canonico(self) -> list[str]:
        """Orden determinista aguas abajo -> aguas arriba (independiente del orden en el JSON):
        primero tramos de salida exterior, luego tramos-ruta de cruce, luego accesos de entrada.
        """
        salidas = sorted(t for t in self.tramos if self._es_tramo_salida_exterior(t))
        rutas_cruce = sorted(t for t in self.tramos if self._es_tramo_ruta_cruce(t))
        internos = sorted(
            t for t in self.tramos
            if not self._es_tramo_salida_exterior(t) and not self._es_tramo_ruta_cruce(t)
        )
        return salidas + rutas_cruce + internos

    def paso(self):
        self._generar()
        movidos_este_paso: set[int] = set()
        for tramo in self._orden_tramos_canonico():
            self._mover_tramo(tramo, movidos_este_paso)
        if isinstance(self.dt, int):
            self.t += self.dt
        else:
            self.t = round(self.t + self.dt, 6)

    def correr(self, pasos: int, visual_cada: int = 0):
        for k in range(pasos):
            self.paso()
            if visual_cada and k % visual_cada == 0:
                self.dibujar_consola()
        return self.metricas()

    # ---------------------------------------------------------- 5. métricas

    def metricas(self) -> dict:
        en_red = len(self.vehiculos)
        tiempos_activos = sum(v.tiempo_viaje for v in self.vehiculos)
        demoras_activos = sum(max(0.0, v.tiempo_viaje - v.tiempo_libre) for v in self.vehiculos)

        total_contabilizados = max(en_red + self.completados, 1)
        tiempo_total = self.tiempo_viaje_completados + tiempos_activos
        demora_total = self.demora_completados + demoras_activos
        demora_prom_veh = demora_total / total_contabilizados

        vel_prom_kmh = (
            sum(v.vel * 3.6 for v in self.vehiculos) / en_red
            if en_red > 0 else 0.0
        )

        # Métricas ponderadas por ocupación de pasajeros
        pers_activas = sum(v.ocupacion for v in self.vehiculos)
        total_pers = max(self.personas_completadas + pers_activas, 1.0)
        tiempo_pers_total = self.tiempo_viaje_personas_completadas + sum(
            v.tiempo_viaje * v.ocupacion for v in self.vehiculos
        )
        demora_pers_total = self.demora_personas_completadas + sum(
            max(0.0, v.tiempo_viaje - v.tiempo_libre) * v.ocupacion for v in self.vehiculos
        )

        # Desglose por tipo de vehículo (auto, bus, moto, camion)
        desglose_tipos = {}
        for tipo in ("auto", "bus", "moto", "camion"):
            act_t = [v for v in self.vehiculos if v.tipo == tipo]
            comp_t = self.por_tipo_completados[tipo]
            tot_t = len(act_t) + comp_t
            t_sum = self.por_tipo_tiempo[tipo] + sum(v.tiempo_viaje for v in act_t)
            d_sum = self.por_tipo_demora[tipo] + sum(max(0.0, v.tiempo_viaje - v.tiempo_libre) for v in act_t)
            desglose_tipos[tipo] = {
                "en_red": len(act_t),
                "completados": comp_t,
                "ocupacion": OCUPACION_PASAJEROS[tipo],
                "tiempo_viaje_prom_s": round(t_sum / tot_t, 1) if tot_t > 0 else 0.0,
                "demora_prom_s": round(d_sum / tot_t, 1) if tot_t > 0 else 0.0,
            }

        por_calle = {}
        veh_por_tramo: dict[str, list[Vehiculo]] = defaultdict(list)
        for v in self.vehiculos:
            veh_por_tramo[v.tramo].append(v)

        for tramo, spec in self.tramos.items():
            if self._es_tramo_ruta_cruce(tramo):
                continue
            n = self.cola_muestras[tramo]
            largo = float(spec["largo"])
            cola_act = self.cola_metros(tramo)
            vs_t = veh_por_tramo[tramo]
            v_prom = (sum(v.vel * 3.6 for v in vs_t) / len(vs_t)) if vs_t else 0.0
            spillback = bool(
                (cola_act >= largo * 0.90)
                or (self.cola_max[tramo] >= largo * 0.95)
                or (self.rechazados_entrada[tramo] > 0)
            )
            spillback_activo = bool(
                (cola_act >= largo * 0.90)
                or (self.rechazados_ultimo_paso[tramo] > 0)
            )
            por_calle[tramo] = {
                "largo_m": round(largo, 1),
                "carriles_totales": self.carriles_totales.get(tramo, 1),
                "carriles_activos": self.carriles_activos.get(tramo, 1),
                "sentido": self.sentidos.get(tramo, "normal"),
                "cola_actual_m": round(cola_act, 1),
                "cola_max_m": round(self.cola_max[tramo], 1),
                "cola_prom_m": round(self.cola_suma[tramo] / max(n, 1), 1),
                "vehiculos_ahora": len(vs_t),
                "velocidad_prom_kmh": round(v_prom, 1),
                "spillback": spillback,
                "spillback_activo": spillback_activo,
                "ingresos_veh": self.ingresos_por_tramo[tramo],
                "rechazados": self.rechazados_entrada[tramo],
                "flujo_sim_veh_h": round(self.ingresos_por_tramo[tramo] * 3600.0 / max(float(self.t), 1.0), 1),
            }

        intersecciones = {}
        for nodo, sem in self.semaforos.items():
            accesos = [
                t for t, s in self.tramos.items()
                if s.get("hasta") == nodo and not self._es_tramo_ruta_cruce(t)
            ]
            accesos_set = set(accesos)
            rutas_nodo = [
                t for t, s in self.tramos.items()
                if self._es_tramo_ruta_cruce(t) and s.get("ruta_de") in accesos_set
            ]
            vs_nodo = [v for t in (accesos + rutas_nodo) for v in veh_por_tramo[t]]
            if vs_nodo:
                dem_nodo = sum(max(0.0, v.tiempo_viaje - v.tiempo_libre) for v in vs_nodo) / len(vs_nodo)
            else:
                dem_nodo = demora_prom_veh
            cola_nodo = sum(por_calle[t]["cola_actual_m"] for t in accesos if t in por_calle)
            spill_cnt = sum(1 for t in accesos if por_calle.get(t, {}).get("spillback"))
            intersecciones[nodo] = {
                "demora_prom_s": round(dem_nodo, 1),
                "los": clasificar_los(dem_nodo),
                "cola_total_m": round(cola_nodo, 1),
                "ciclo": sem.ciclo,
                "desfase": sem.desfase,
                "spillback_count": spill_cnt,
            }

        tiempos_od = {}
        for clave, tiempos in self.od_tiempos.items():
            if not tiempos or "->" not in clave:
                continue
            orig, dest = clave.split("->", 1)
            t_prom = sum(tiempos) / len(tiempos)
            l_orig = float(self.tramos.get(orig, {}).get("largo", 0))
            l_dest = float(self.tramos.get(dest, {}).get("largo", 0))
            cruce_id = f"cruce_{orig}_{dest}"
            l_cruce = float(self.tramos.get(cruce_id, {}).get("largo", 20.0))
            dist_m = l_orig + l_cruce + l_dest
            tiempos_od[clave] = {
                "origen": orig,
                "destino": dest,
                "n": len(tiempos),
                "tiempo_prom_s": round(t_prom, 1),
                "tiempo_min_s": round(min(tiempos), 1),
                "tiempo_max_s": round(max(tiempos), 1),
                "dist_m": round(dist_m, 1),
                "vel_prom_kmh": round((dist_m / max(t_prom, 0.1)) * 3.6, 1) if dist_m > 0 else 0.0,
            }

        return {
            "tiempo_simulado_s": self.t,
            "completados": self.completados,
            "pendientes_en_red": en_red,
            "eliminados_por_corte": self.eliminados_corte,
            "generados": self.next_id,
            "velocidad_prom_kmh": round(vel_prom_kmh, 1),
            "tiempo_viaje_prom_s": round(tiempo_total / total_contabilizados, 1),
            "demora_prom_s_por_vehiculo": round(demora_prom_veh, 1),
            "los_global": clasificar_los(demora_prom_veh),
            "personas_completadas": round(self.personas_completadas, 1),
            "personas_en_red": round(pers_activas, 1),
            "tiempo_viaje_prom_s_por_persona": round(tiempo_pers_total / total_pers, 1),
            "demora_prom_s_por_persona": round(demora_pers_total / total_pers, 1),
            "desglose_tipos": desglose_tipos,
            "intersecciones": intersecciones,
            "tiempos_od": tiempos_od,
            "por_calle": por_calle,
        }

    # ---------------------------------------------------------- ondas

    def flujo_reciente(self, tramo: str, ventana_s: float = 30.0) -> float:
        """Flujo reciente [veh/h] del tramo en la ventana de tiempo (promedio móvil)."""
        t_min = self.t - ventana_s
        llegadas = [t for t in self._llegadas_tramo.get(tramo, []) if t >= t_min]
        self._llegadas_tramo[tramo] = llegadas
        return len(llegadas) / ventana_s * 3600.0 if ventana_s > 0 else 0.0

    def ondas(self, modo_ajuste=None) -> dict:
        """Representación en ondas del sistema vial con ajuste HCM (`ondas.py`)."""
        from ondas import construir_ondas, MODO_AJUSTE
        modo = modo_ajuste or MODO_AJUSTE
        return construir_ondas(self, modo=modo)

    def tiempos_estimados_cruce(self) -> dict:
        """Estima el tiempo que le tomará a cada vehículo cruzar la intersección.

        Usa el modelo de tiemposem.py (d1) con parámetros derivados del
        escenario y el estado actual del simulador:
          - s  = flujo de saturación del corredor (1800 veh/h x carriles activos)
          - g  = verde efectivo (dur_verde - 4 s de pérdida por fase, REDEVU)
          - C  = ciclo del semáforo
          - v  = demanda del corredor (promedio acumulado estable)
          - P  = proporción de vehículos que llega en verde (g / C)

        El estimado decrece monotónicamente al acercarse a la línea de detención:
        t_llegada = distancia restante / velocidad de referencia (no colapsa al frenar).

        Retorna {id_vehiculo: {tiempo_estimado_cruce_s, t_llegada_s, demora_semaforo_s}}.
        """
        from tiemposem import d1

        # Fase por tramo del semáforo principal
        fase_info = {}
        for sem in self.semaforos.values():
            acum = 0.0
            for fase in sem.fases:
                for tramo in fase.get('ejes_in', []):
                    fase_info[tramo] = (acum, fase.get('dur_verde', 0.0))
                acum += fase.get('dur_verde', 0.0) + fase.get('dur_amarillo', 0.0) + fase.get('dur_todo_rojo', 0.0)

        resultados = {}
        for v in self.vehiculos:
            largo = float(self.tramos[v.tramo]['largo'])
            restante = max(0.0, largo - v.pos)
            # Velocidad de referencia: velocidad libre del corredor (no colapsa al frenar),
            # de modo que t_llegada decrece monotónicamente al acercarse a la línea.
            vel_libre = max(1.0, float(self.tramos[v.tramo].get('vel_kmh', 50)) / 3.6)
            vel_ref = max(v.vel, vel_libre * 0.6)
            t_llegada = restante / vel_ref

            nodo = self.tramos[v.tramo].get('hasta')
            sem = self.semaforos.get(nodo)
            d_val = 0.0
            if sem:
                inicio, dur_verde = fase_info.get(v.tramo, (0.0, sem.ciclo * 0.4))
                C = float(sem.ciclo)
                # Verde efectivo: restar 4 s de pérdida por fase (REDEVU)
                g = max(1.0, float(dur_verde) - 4.0)
                # Saturación por corredor: 1800 veh/h por carril activo
                carriles = max(1, int(self.carriles_activos.get(v.tramo, 1)))
                s = 1800.0 * carriles
                # Demanda: promedio acumulado (estable) con fallback al promedio móvil
                dem = float(self.metricas().get('por_calle', {}).get(v.tramo, {}).get('flujo_sim_veh_h', 0.0))
                if dem <= 0.0:
                    dem = self.flujo_reciente(v.tramo, ventana_s=60.0)
                P = g / C if C > 0 else 0.4
                try:
                    d_val = d1(s, g, C, dem, P)
                except Exception:
                    d_val = 0.0

            # Tiempo fijo de cruce del cruce (~3 s)
            t_cruzar = 3.0 if sem else 0.0

            resultados[v.id] = {
                'tiempo_estimado_cruce_s': round(t_llegada + d_val + t_cruzar, 1),
                't_llegada_s': round(t_llegada, 1),
                'demora_semaforo_s': round(d_val, 1),
            }
        return resultados

    # ---------------------------------------------------------- visualización

    def dibujar_consola(self):
        """Vista ASCII: cada tramo es una línea; cada partícula un símbolo."""
        simbolos = {"moto": ".", "auto": "o", "bus": "O", "camion": "X"}
        print(f"\n--- t = {self.t}s ---")
        for tramo, spec in self.tramos.items():
            largo = max(float(spec["largo"]), 1.0)
            n = max(int(largo / 10), 10)   # 1 char cada ~10 m
            linea = ["-"] * n
            for v in self.vehiculos_en(tramo):
                idx = min(n - 1, max(0, int(v.pos / largo * n)))
                linea[n - 1 - idx] = simbolos.get(v.tipo, "o")
            sem = self.semaforos.get(spec.get("hasta"))
            est = sem.estado(self.t, tramo) if sem else "rojo"
            luz = "G" if est == "verde" else ("Y" if est == "amarillo" else "R")
            print(f"{tramo:>14} [{luz}] |{''.join(linea)}|")

    # ---------------------------------------------------------- 4. config dinámica

    def aplicar_cambios(self, cambios: dict):
        """Modifica en caliente: fases/semáforos, desfase, carriles/sentidos, rutas,
        composición vehicular, capacidades, tasas de llegada y entropía.
        """
        if "entropia" in cambios:
            self.entropia = min(1.0, max(0.0, float(cambios["entropia"])))
        if "margen_seguridad" in cambios:
            self.margen = max(0.1, float(cambios["margen_seguridad"]))
        if "semaforos" in cambios:
            for n, s in cambios["semaforos"].items():
                self.semaforos[n] = Semaforo(s)
        if "semaforos_desfase" in cambios:
            for n, d in (cambios["semaforos_desfase"] or {}).items():
                if n in self.semaforos:
                    val = float(d)
                    self.semaforos[n].desfase = int(val) if val.is_integer() else val
        if "rutas" in cambios:
            for tramo_in, dist in cambios["rutas"].items():
                if dist is None:
                    self.rutas.pop(tramo_in, None)
                else:
                    # Normalizar destinos directos (`*_out`) a `cruce_{in}_{out}` si existen en la topología
                    norm_dist: dict[str, float] = {}
                    for dest, prob in dist.items():
                        cruce_id = f"cruce_{tramo_in}_{dest}"
                        if (not self._es_tramo_ruta_cruce(dest)) and (cruce_id in self.tramos):
                            norm_dist[cruce_id] = float(prob)
                        else:
                            norm_dist[dest] = float(prob)
                    self.rutas[tramo_in] = norm_dist
                    if norm_dist:
                        self._tramos_con_rutas_origen.add(tramo_in)
        if "carriles" in cambios:
            for tramo_id, spec_c in (cambios["carriles"] or {}).items():
                if tramo_id not in self.tramos:
                    continue
                if isinstance(spec_c, (int, float)):
                    tot = self.carriles_totales[tramo_id]
                    act = max(0, min(tot, int(spec_c)))
                    sentido = self.sentidos[tramo_id]
                else:
                    tot_raw = spec_c.get("totales", self.carriles_totales[tramo_id])
                    tot = max(1, min(5, int(tot_raw)))
                    act_raw = spec_c.get("activos", min(self.carriles_activos[tramo_id], tot))
                    act = max(0, min(tot, int(act_raw)))
                    sent_raw = spec_c.get("sentido", self.sentidos[tramo_id])
                    sentido = "invertido" if sent_raw == "invertido" else "normal"
                self.carriles_totales[tramo_id] = tot
                self.carriles_activos[tramo_id] = act
                self.sentidos[tramo_id] = sentido
                self.tramos[tramo_id]["carriles"] = tot
                self.tramos[tramo_id]["sentido"] = sentido
                self.ocupacion_maxima[tramo_id] = self.ocupacion_por_carril[tramo_id] * act
                # Sincronizar carriles de tramos-ruta de cruce conectados
                for cid, cspec in self.tramos.items():
                    if self._es_tramo_ruta_cruce(cid) and (
                        cspec.get("ruta_de") == tramo_id or cspec.get("ruta_hacia") == tramo_id
                    ):
                        c_de = self.carriles_totales.get(cspec.get("ruta_de", ""), 2)
                        c_ha = self.carriles_totales.get(cspec.get("ruta_hacia", ""), 2)
                        c_tot = max(1, min(c_de, c_ha))
                        self.carriles_totales[cid] = c_tot
                        self.carriles_activos[cid] = c_tot
                        self.tramos[cid]["carriles"] = c_tot
                        self.ocupacion_maxima[cid] = self.ocupacion_por_carril[cid] * c_tot
        if "probabilidad_tipo" in cambios:
            pesos = {
                t: max(0.0, float(cambios["probabilidad_tipo"].get(t, self.probabilidad_tipo.get(t, 0.0))))
                for t in RADIOS
            }
            suma = sum(pesos.values())
            if suma > 0:
                self.probabilidad_tipo = {t: round(w / suma, 4) for t, w in pesos.items()}
        if "ocupacion_maxima" in cambios:
            for k, val in cambios["ocupacion_maxima"].items():
                self.ocupacion_maxima[k] = float(val)
        if "entradas" in cambios:
            for tramo_id, tasa in cambios["entradas"].items():
                if tramo_id in self.tramos:
                    self.entradas[tramo_id] = max(0.0, float(tasa))

        # --- Cortar calles: eliminar tramos (y sus tramos-ruta de cruce asociados) ---
        if "tramos_ocultos" in cambios:
            ocultos = list(cambios["tramos_ocultos"] or [])
            # Incluir también los tramos-ruta `cruce_*` cuyo origen o destino sea una calle cortada
            ocultos_set = set(ocultos)
            for cid, cspec in list(self.tramos.items()):
                if self._es_tramo_ruta_cruce(cid) and (
                    cspec.get("ruta_de") in ocultos_set or cspec.get("ruta_hacia") in ocultos_set
                ):
                    ocultos_set.add(cid)
            for tramo in ocultos_set:
                antes = len(self.vehiculos)
                self.vehiculos = [v for v in self.vehiculos if v.tramo != tramo]
                self.eliminados_corte += antes - len(self.vehiculos)
                for tramo_in, dist in list(self.rutas.items()):
                    if tramo in dist:
                        nuevo = {t: p for t, p in dist.items() if t != tramo}
                        if nuevo:
                            self.rutas[tramo_in] = nuevo
                        else:
                            self.rutas.pop(tramo_in, None)
                self.rutas.pop(tramo, None)
                self.entradas.pop(tramo, None)
                self.ocupacion_maxima.pop(tramo, None)
                self.carriles_totales.pop(tramo, None)
                self.carriles_activos.pop(tramo, None)
                self.sentidos.pop(tramo, None)
                self.tramos.pop(tramo, None)

        self.reasignar_rutas_prohibidas()


# ================================================================== EJEMPLO ==========

EJEMPLO = {
    "dt": 1,
    "margen_seguridad": 2.5,
    "entropia": 0.2,
    "tramos": {
        # Cruce único: 4 entradas (N,S,E,O) y 4 salidas de la red
        "N_in":  {"largo": 120, "vel_kmh": 50, "hasta": "CRUCE"},
        "S_in":  {"largo": 120, "vel_kmh": 50, "hasta": "CRUCE"},
        "E_in":  {"largo": 120, "vel_kmh": 50, "hasta": "CRUCE"},
        "O_in":  {"largo": 120, "vel_kmh": 50, "hasta": "CRUCE"},
        "N_out": {"largo": 120, "vel_kmh": 50, "hasta": "N"},
        "S_out": {"largo": 120, "vel_kmh": 50, "hasta": "S"},
        "E_out": {"largo": 120, "vel_kmh": 50, "hasta": "E"},
        "O_out": {"largo": 120, "vel_kmh": 50, "hasta": "O"},
    },
    "semaforos": {
        "CRUCE": {
            "ciclo": 60,
            "fases": [
                {"ejes_in": ["N_in", "S_in"], "dur_verde": 25},
                {"ejes_in": ["E_in", "O_in"], "dur_verde": 30},
            ],
        }
    },
    "entradas": {"N_in": 700, "S_in": 700, "E_in": 400, "O_in": 400},
    "rutas": {
        # Popularidad de cada ruta desde cada acceso (renormalizable en caliente)
        "N_in": {"N_out": 0.6, "E_out": 0.2, "O_out": 0.2},
        "S_in": {"S_out": 0.6, "E_out": 0.2, "O_out": 0.2},
        "E_in": {"E_out": 0.7, "S_out": 0.3},
        "O_in": {"O_out": 0.7, "N_out": 0.3},
    },
}


def main(argv=None):
    ap = argparse.ArgumentParser(description="Simulador de partículas viales")
    ap.add_argument("--escenario", help="JSON de escenario (si no, usa el ejemplo)")
    ap.add_argument("--cambios", help="JSON de cambios en caliente a mitad de corrida")
    ap.add_argument("--t_cambio", type=int, default=600,
                    help="segundo de simulación donde aplicar --cambios")
    ap.add_argument("--pasos", type=int, default=1200)
    ap.add_argument("--visual", type=int, default=0,
                    help="dibujar en consola cada N pasos (0 = nunca)")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args(argv)

    if args.escenario:
        with open(args.escenario, encoding="utf-8") as f:
            config = json.load(f)
    else:
        config = EJEMPLO

    sim = Simulador(config, seed=args.seed)

    cambios = None
    if args.cambios:
        with open(args.cambios, encoding="utf-8") as f:
            cambios = json.load(f)

    # Corrida con cambio de escenario a mitad (misma semilla/demanda base)
    hasta_cambio = min(args.t_cambio, args.pasos)
    res1 = sim.correr(hasta_cambio, visual_cada=args.visual)
    if cambios:
        sim.aplicar_cambios(cambios)           # <- cambio en caliente
        resto = args.pasos - hasta_cambio
        res2 = sim.correr(resto, visual_cada=args.visual)
        # res1 = antes del cambio, res2 = acumulado al final
        print("\n=== MÉTRICAS AL FINAL (incluye cambio en caliente) ===")
        print(json.dumps(res2, indent=2, ensure_ascii=False))
        print("\nMétricas previas al cambio:")
        print(json.dumps(res1, indent=2, ensure_ascii=False))
    else:
        print("\n=== MÉTRICAS ===")
        print(json.dumps(res1, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
