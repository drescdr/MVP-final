#!/usr/bin/env python3
"""Entrypoint compatible con Render / Procfile que delega en `visualizador.py`."""

import sys
from visualizador import main

if __name__ == "__main__":
    raise SystemExit(main())
