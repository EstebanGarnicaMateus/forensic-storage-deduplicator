# -*- coding: utf-8 -*-
r"""
PASO 3: Cuarentena segura de duplicados (NUNCA borra archivos).
- Mueve copias descartadas DENTRO DE SU PROPIO DISCO a:
      <Unidad>:\_REVISAR_DUPLICADOS\<EXACTO|FOTO_PARECIDA>\<ruta_original>
  Al ser dentro del mismo disco, es instantaneo y ocupa 0 bytes adicionales.
- Verifica que la copia CONSERVAR exista antes de mover cualquier duplicado.
- Registra cada movimiento en estado/historial_movimientos.jsonl (100% reversible).
- En Android no borra nada: genera reportes/android_ya_respaldados.csv.
- Por defecto corre en modo simulacion (--dry-run). Usa --ejecutar para aplicar.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
from collections import defaultdict
from pathlib import Path
from typing import Any

from common import (
    ESTADO_DIR,
    REPORTES_DIR,
    append_history,
    format_bytes,
    init_db,
    safe_unique_dest,
)

PLAN_DUP_PATH = ESTADO_DIR / "plan_duplicados.json"
ANDROID_DUP_CSV = REPORTES_DIR / "android_ya_respaldados.csv"


def get_quarantine_root(abs_path: str) -> Path:
    p = Path(abs_path)
    anchor = p.anchor
    if anchor:
        return Path(anchor) / "_REVISAR_DUPLICADOS"
    return p.parent / "_REVISAR_DUPLICADOS"


def main() -> None:
    parser = argparse.ArgumentParser(description="Mueve duplicados descartados a _REVISAR_DUPLICADOS.")
    parser.add_argument(
        "--ejecutar",
        action="store_true",
        help="Aplica los movimientos reales. Sin esta bandera solo simula (--dry-run).",
    )
    parser.add_argument(
        "--solo-exactos",
        action="store_true",
        help="Mover solo duplicados exactos (omitir fotos parecidas).",
    )
    parser.add_argument(
        "--solo-fuente",
        type=str,
        default=None,
        help="Limitar a una sola fuente (ej. disco_4tb, disco_1tb, laptop).",
    )
    args = parser.parse_args()

    if not PLAN_DUP_PATH.is_file():
        raise FileNotFoundError(
            f"No existe {PLAN_DUP_PATH}. Ejecuta primero: python 02_reporte_y_propuestas.py"
        )

    with open(PLAN_DUP_PATH, "r", encoding="utf-8") as f:
        plan = json.load(f)

    conn = init_db()
    dry_run = not args.ejecutar

    print("=" * 72)
    print(f"  PASO 3: CUARENTENA DE DUPLICADOS ({'SIMULACION DRY-RUN' if dry_run else 'EJECUCION REAL'})")
    print("=" * 72)

    moved_by_source: dict[str, int] = defaultdict(int)
    bytes_by_source: dict[str, int] = defaultdict(int)
    skipped_missing = 0
    skipped_master_missing = 0
    errors = 0
    android_already_backed_up: list[dict[str, Any]] = []

    for g in plan.get("groups", []):
        tipo = g["tipo_duplicado"]
        if args.solo_exactos and tipo != "EXACTO":
            continue

        master = g["conservar"]
        master_is_android = master["source_type"].startswith("android_")

        # Seguridad: si el archivo maestro es local, verificar que aun exista antes de mover duplicados
        if not master_is_android and not Path(master["abs_path"]).is_file():
            skipped_master_missing += 1
            continue

        for d in g["descartar"]:
            src_id = d["source_id"]
            if args.solo_fuente and src_id != args.solo_fuente:
                continue

            # En Android no movemos aqui; registramos que ya tiene copia mejor en PC/Disco
            if d["source_type"].startswith("android_"):
                if not master_is_android:
                    android_already_backed_up.append(
                        {
                            "ANDROID_SOURCE": src_id,
                            "RUTA_ANDROID": d["abs_path"],
                            "TAMANIO_BYTES": d["size_bytes"],
                            "TIPO_DUPLICADO": tipo,
                            "COPIA_CONSERVADA_EN": master["source_id"],
                            "RUTA_CONSERVADA": master["abs_path"],
                        }
                    )
                    if not dry_run:
                        conn.execute(
                            "UPDATE files SET status='VERIFIED_DUPLICATE_ON_ANDROID', dest_path=?, verified_sha256=? WHERE id=?",
                            (master["abs_path"], d.get("sha256"), d["id"]),
                        )
                continue

            src_path = Path(d["abs_path"])
            if not src_path.is_file():
                skipped_missing += 1
                continue

            q_root = get_quarantine_root(d["abs_path"])
            rel_clean = d["rel_path"].lstrip("\\/")
            dest_path = safe_unique_dest(q_root / tipo / rel_clean)

            if dry_run:
                moved_by_source[src_id] += 1
                bytes_by_source[src_id] += d["size_bytes"]
            else:
                try:
                    dest_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src_path), str(dest_path))
                    append_history(
                        "QUARANTINE_DUPLICATE",
                        str(src_path),
                        str(dest_path),
                        {"tipo": tipo, "source_id": src_id, "file_id": d["id"]},
                    )
                    conn.execute(
                        "UPDATE files SET status='QUARANTINED', dest_path=? WHERE id=?",
                        (str(dest_path), d["id"]),
                    )
                    moved_by_source[src_id] += 1
                    bytes_by_source[src_id] += d["size_bytes"]
                except OSError:
                    errors += 1

    if not dry_run:
        conn.commit()

    if android_already_backed_up:
        with open(ANDROID_DUP_CSV, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=[
                    "ANDROID_SOURCE", "RUTA_ANDROID", "TAMANIO_BYTES",
                    "TIPO_DUPLICADO", "COPIA_CONSERVADA_EN", "RUTA_CONSERVADA",
                ],
            )
            writer.writeheader()
            writer.writerows(android_already_backed_up)

    print("\nResumen por almacenamiento (archivos -> _REVISAR_DUPLICADOS):")
    total_files = 0
    total_bytes = 0
    for src, cnt in sorted(moved_by_source.items(), key=lambda x: bytes_by_source[x[0]], reverse=True):
        b = bytes_by_source[src]
        total_files += cnt
        total_bytes += b
        print(f"  - {src:<24}: {cnt:>8,} archivos | {format_bytes(b)}")

    print(f"\nTOTAL {'(simulado)' if dry_run else '(movido a cuarentena)'}: {total_files:,} archivos | {format_bytes(total_bytes)}")
    if android_already_backed_up:
        ab = sum(x["TAMANIO_BYTES"] for x in android_already_backed_up)
        print(
            f"Android ya respaldados en PC/Discos: {len(android_already_backed_up):,} archivos "
            f"({format_bytes(ab)}) -> ver {ANDROID_DUP_CSV}"
        )
    if skipped_missing:
        print(f"Omitidos (ya no estaban en su ruta): {skipped_missing:,}")
    if skipped_master_missing:
        print(f"Grupos omitidos por seguridad (copia maestra no encontrada): {skipped_master_missing:,}")
    if errors:
        print(f"Errores de movimiento (permisos/en uso): {errors:,}")

    if dry_run:
        print("\n[MODO SIMULACION] Ningun archivo fue movido.")
        print("Para ejecutar realmente: python 03_cuarentena_duplicados.py --ejecutar")
    else:
        print("\n[OK] Duplicados movidos a <Unidad>:\\_REVISAR_DUPLICADOS.")
        print("TIP IMPORTANTE (4TB casi lleno):")
        print("  Revisa la carpeta _REVISAR_DUPLICADOS en tu disco de 4TB y, cuando estes 100% seguro,")
        print("  eliminala manualmente para liberar ese espacio ANTES de correr el Paso 4.")
        print("  (Si necesitas revertir algun movimiento, ejecuta: python 99_deshacer_movimientos.py)")


if __name__ == "__main__":
    main()
