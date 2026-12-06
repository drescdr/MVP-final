#!/usr/bin/env python3
"""Instalador del Gemelo Digital Urbano — Cruce Tobalaba (MVP Final).

Uso:
    python install.py             Instala el entorno web y ofrece ejecutar la app.
    python install.py --run       Instala y arranca la app inmediatamente.
    python install.py --cv        Además instala el pipeline CV offline (PyTorch CUDA + YOLO, pesado).
    python install.py --cv-cpu    Además instala el pipeline CV offline (PyTorch CPU).
    python install.py --no-venv   Usa el Python actual sin crear entorno virtual.
"""

import argparse
import os
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
VENV_DIR = BASE_DIR / ".venv"
MIN_PYTHON = (3, 11)


def info(msg):
    print(f"[install] {msg}", flush=True)


def fail(msg):
    print(f"[install] ERROR: {msg}", file=sys.stderr)
    raise SystemExit(1)


def check_python():
    v = sys.version_info
    if (v.major, v.minor) < MIN_PYTHON:
        fail(
            f"Se requiere Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ "
            f"(detectado {v.major}.{v.minor}.{v.micro}). Instálalo desde python.org."
        )
    info(f"Python detectado: {v.major}.{v.minor}.{v.micro}")


def venv_python():
    if os.name == "nt":
        return VENV_DIR / "Scripts" / "python.exe"
    return VENV_DIR / "bin" / "python"


def _verificar_venv(py):
    r = subprocess.run([str(py), "-c", "import sys"], capture_output=True)
    if r.returncode != 0:
        fail(
            f"El entorno virtual no es usable (esperado: {py}). "
            "Elimina la carpeta .venv y vuelve a ejecutar install.py."
        )


def crear_venv():
    py = venv_python()
    if py.exists():
        info(f"Entorno virtual existente: {VENV_DIR}")
        _verificar_venv(py)
        return py
    info(f"Creando entorno virtual en {VENV_DIR} ...")
    r = subprocess.run([sys.executable, "-m", "venv", str(VENV_DIR)], cwd=BASE_DIR)
    if r.returncode != 0:
        fail("No se pudo crear el entorno virtual (¿falta python3-venv?).")
    py = venv_python()
    if not py.exists():
        fail(f"El entorno virtual no se creó correctamente (esperado: {py}).")
    _verificar_venv(py)
    return py


def pip_install(py, *args):
    cmd = [str(py), "-m", "pip", "install", *args]
    info("Ejecutando: " + " ".join(cmd))
    r = subprocess.run(cmd, cwd=BASE_DIR)
    if r.returncode != 0:
        fail("Fallo la instalación de dependencias (ver salida de pip arriba).")


def instalar_web(py, upgrade_pip=True):
    if upgrade_pip:
        info("Actualizando pip ...")
        pip_install(py, "--upgrade", "pip")
    else:
        info("Usando Python del sistema: no se actualiza pip (--no-venv).")
    info("Instalando dependencias web (requirements-web.txt — solo stdlib) ...")
    pip_install(py, "-r", "requirements-web.txt")


def _tiene_gpu():
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=10,
        )
        return r.returncode == 0 and bool(r.stdout.strip())
    except Exception:
        return False


def instalar_cv(py, cpu):
    if cpu:
        info("Instalando PyTorch CPU + torchvision ...")
        pip_install(
            py, "torch", "torchvision",
            "--index-url", "https://download.pytorch.org/whl/cpu",
        )
    else:
        if sys.platform == "darwin":
            fail("PyTorch CUDA no está disponible en macOS. Usa --cv-cpu en su lugar.")
        if not _tiene_gpu():
            info("AVISO: no se detectó GPU NVIDIA con nvidia-smi.")
            info("Si no tienes GPU, usa --cv-cpu en su lugar.")
        info("Instalando PyTorch CUDA (cu124) + torchvision ...")
        pip_install(
            py, "torch", "torchvision",
            "--index-url", "https://download.pytorch.org/whl/cu124",
        )
    info("Instalando dependencias del pipeline CV (requirements.txt) ...")
    pip_install(py, "-r", "requirements.txt")


def ejecutar_app(py):
    cmd = [str(py), "app.py"]
    info("Arrancando la app: " + " ".join(cmd))
    info("Presiona Ctrl+C para detenerla.")
    subprocess.call(cmd, cwd=BASE_DIR)


def main():
    ap = argparse.ArgumentParser(
        description="Instalador del Gemelo Digital Urbano — Cruce Tobalaba (MVP Final).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    ap.add_argument("--run", action="store_true", help="Arranca la app tras instalar.")
    ap.add_argument("--no-run", action="store_true", help="No arranca la app tras instalar.")
    ap.add_argument("--cv", action="store_true", help="Instala también el pipeline CV offline (PyTorch CUDA).")
    ap.add_argument("--cv-cpu", action="store_true", help="Instala también el pipeline CV offline (PyTorch CPU).")
    ap.add_argument("--no-venv", action="store_true", help="No crea entorno virtual; usa el Python actual.")
    args = ap.parse_args()

    if args.cv and args.cv_cpu:
        fail("Usa --cv o --cv-cpu, no ambos.")

    check_python()

    if args.no_venv:
        py = Path(sys.executable)
        info(f"Usando Python actual (--no-venv): {py}")
    else:
        py = crear_venv()

    instalar_web(py, upgrade_pip=not args.no_venv)

    if args.cv or args.cv_cpu:
        instalar_cv(py, cpu=args.cv_cpu)

    info("Instalación completada.")

    should_run = args.run
    if not args.run and not args.no_run:
        try:
            if sys.stdin.isatty():
                answer = input("¿Arrancar la app ahora? [s/N] ").strip().lower()
                should_run = answer in ("s", "si", "y", "yes")
        except (EOFError, KeyboardInterrupt):
            should_run = False

    if should_run:
        ejecutar_app(py)
    else:
        info("Para ejecutar la app:")
        print(f"    {py} app.py", flush=True)


if __name__ == "__main__":
    main()
