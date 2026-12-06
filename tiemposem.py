from math import sqrt


def _validar_parametros(s: float, g: float, C: float, v: float, P: float = 0.5, T: float = 0.25) -> None:
    if C <= 0:
        raise ValueError(f"El tiempo de ciclo C debe ser > 0 (recibido: {C}).")
    if s <= 0:
        raise ValueError(f"El flujo de saturación s debe ser > 0 (recibido: {s}).")
    if not (0 < g <= C):
        raise ValueError(f"El verde efectivo g debe cumplir 0 < g <= C (recibido: g={g}, C={C}).")
    if v < 0:
        raise ValueError(f"La demanda v no puede ser negativa (recibido: {v}).")
    if not (0.0 <= P <= 1.0):
        raise ValueError(f"La proporción P debe estar en [0, 1] (recibido: {P}).")
    if T <= 0:
        raise ValueError(f"El horizonte T debe ser > 0 (recibido: {T}).")


def d1(s: float, g: float, C: float, v: float, P: float) -> float:
    _validar_parametros(s=s, g=g, C=C, v=v, P=P)
    if g >= C:
        return 0.0
    c = s * g / C
    X = v / c
    PF = (1 - P) / (1 - g / C)
    num = 0.5 * C * (1 - g / C) ** 2 * PF
    den = max(1e-9, 1 - (min(1.0, X) * g / C))
    return num / den


def d2(T: float, s: float, g: float, C: float, v: float, k: float = 0.5, I: float = 1.0) -> float:
    _validar_parametros(s=s, g=g, C=C, v=v, T=T)
    c = s * g / C
    X = v / c
    rad = max(0.0, (X - 1) ** 2 + (8 * k * I * X) / (c * T))
    return 900 * T * ((X - 1) + sqrt(rad))


def d3(Q: float, T: float, s: float, g: float, C: float, v: float) -> float:
    _validar_parametros(s=s, g=g, C=C, v=v, T=T)
    if Q <= 0:
        return 0.0
    c = s * g / C
    X = v / c
    if X >= 1:
        t = T
        u = 1.0
    else:
        t = min(T, Q / (c * (1 - X)))
        u = (1 - c * T * (1 - X) / Q) if t == T else 0.0
    return 1800 * Q * (1 + u) * t / (c * T)


def programa() -> float:
    s = float(input("Ingrese el flujo de saturación (veh/h): "))
    g = float(input("Ingrese el tiempo verde efectivo (s): "))
    C = float(input("Ingrese el tiempo de ciclo (s): "))
    v = float(input("Ingrese la demanda (veh/h): "))
    P = float(input("Ingrese la proporción de vehículos que llega en verde (0 a 1): "))
    Q = float(input("Ingrese la cola existente (veh): "))
    T = float(input("Ingrese el tiempo evaluado (h, ej. 0.25 para 15 min): "))

    demora_1 = d1(s, g, C, v, P)
    demora_2 = d2(T, s, g, C, v)
    demora_3 = d3(Q, T, s, g, C, v)
    total = demora_1 + demora_2 + demora_3

    print(f"\nd1 = {demora_1:.2f} s/veh")
    print(f"d2 = {demora_2:.2f} s/veh")
    print(f"d3 = {demora_3:.2f} s/veh")
    print(f"Demora total (d) = {total:.2f} s/veh")
    return total


if __name__ == "__main__":
    programa()
