# -*- coding: utf-8 -*-
"""
HERRAMIENTA DE EMERGENCIA / REVERSION: Deshace movimientos locales registrados
en estado/historial_movimientos.jsonl (en orden inverso).
Por defecto corre en --dry-run. Usa --ejecutar para restaurar archivos.
"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

from common import HISTORIAL_PATH


def main() -> None:
    parser = argparse.ArgumentParser(description="Revierte movimientos locales registrados en el historial.")
    parser.add_argument("--ejecutar", action="store_true", help="Restaura los archivos a su ruta original.")
    parser.add_argument(
        "--accion",
        type=str,
        default=None,
        help="Filtrar por tipo de accion (ej. QUARANTINE_DUPLICATE, ORGANIZE_MOVE, LOCAL_STAGE_FREE).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Limita la reversion a los ultimos N movimientos reversibles.",
    )
    args = parser.parse_args()
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit debe ser mayor que 0.")

    if not HISTORIAL_PATH.is_file():
        print("No existe historial de movimientos aun.")
        return

    dry_run = not args.ejecutar
    records = []
    with open(HISTORIAL_PATH, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                records.append(rec)
            except json.JSONDecodeError:
                continue

    reversible_actions = {"QUARANTINE_DUPLICATE", "ORGANIZE_MOVE", "LOCAL_STAGE_FREE"}
    candidates = [
        r for r in reversed(records)
        if r.get("action") in reversible_actions
        and (args.accion is None or r.get("action") == args.accion)
    ]
    if args.limit is not None:
        candidates = candidates[: args.limit]

    print("=" * 72)
    print(f"  REVERSION DE MOVIMIENTOS ({'SIMULACION DRY-RUN' if dry_run else 'EJECUCION REAL'})")
    print("=" * 72)
    print(f"  Registros reversibles encontrados: {len(candidates):,}")

    restored = 0
    skipped = 0
    errors = 0

    for rec in candidates:
        orig = Path(rec["src"])
        curr = Path(rec["dst"])
        if not curr.is_file() or orig.exists():
            skipped += 1
            continue
        if dry_run:
            restored += 1
        else:
            try:
                orig.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(curr), str(orig))
                restored += 1
            except OSError as exc:
                errors += 1
                print(f"  [ERROR] No se pudo restaurar {curr} -> {orig}: {exc}")

    print(f"  Restaurados {'(simulado)' if dry_run else '(reales)'}: {restored:,}")
    if skipped:
        print(f"  Omitidos (ya restaurados o no encontrados): {skipped:,}")
    if errors:
        print(f"  Errores: {errors:,}")
    if dry_run:
        print("\nPara revertir realmente, ejecuta: python 99_deshacer_movimientos.py --ejecutar")


if __name__ == "__main__":
    main()
