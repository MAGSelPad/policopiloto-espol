#!/usr/bin/env python3
"""Genera template.yaml a partir de tools/template_base.yaml y tools/dashboard.json.

  python3 tools/generar_template.py

Edita la infraestructura en tools/template_base.yaml y el panel de CloudWatch en tools/dashboard.json.
El JSON del panel se inserta compacto donde template_base.yaml tiene el marcador @@DASHBOARD_BODY@@.
"""
import json
import os

AQUI = os.path.dirname(os.path.abspath(__file__))
RAIZ = os.path.dirname(AQUI)
base = open(os.path.join(AQUI, "template_base.yaml"), encoding="utf8").read()
panel = json.load(open(os.path.join(AQUI, "dashboard.json"), encoding="utf8"))
assert base.count("@@DASHBOARD_BODY@@") == 1, "template_base.yaml debe tener un solo marcador @@DASHBOARD_BODY@@"
salida = base.replace("@@DASHBOARD_BODY@@", json.dumps(panel, ensure_ascii=False, separators=(",", ":")))
open(os.path.join(RAIZ, "template.yaml"), "w", encoding="utf8").write(salida)
print("template.yaml generado,", len(salida), "bytes")
