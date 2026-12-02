# -*- mode: python ; coding: utf-8 -*-
"""Protected build: same as PowerSupply_ATE.spec, with our code compiled (no bytecode).

Run tools/build_protected.py first (Cython), then:
    venv\Scripts\python.exe -m PyInstaller --noconfirm PowerSupply_ATE_protected.spec
Everything else (data, excludes, both EXEs) comes from PowerSupply_ATE.spec.
"""
from pathlib import Path

PROTECTED_BUILD = True
exec(compile((Path(SPECPATH) / "PowerSupply_ATE.spec").read_text(encoding="utf-8"), "PowerSupply_ATE.spec", "exec"))
