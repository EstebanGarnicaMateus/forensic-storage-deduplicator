# -*- coding: utf-8 -*-
r"""
PASO 5: Liberacion segura de espacio en Laptop, Celular y Tablet (solo archivos VERIFICADOS).
- SOLO procesa archivos ya copiados y verificados por SHA-256 en el disco de 4TB o 1TB
  (status VERIFIED_READY_TO_FREE o VERIFIED_DUPLICATE_ON_ANDROID).
- Re-verifica en tiempo real que el respaldo exista en el disco externo y tenga el mismo tamanio.
- NUNCA borra permanentemente:
    * En Laptop/PC: mueve a <Unidad>:\_LISTO_PARA_BORRAR\<ruta_relativa>
    * En Android:   mueve a /sdcard/_LISTO_PARA_BORRAR/<ruta_relativa>
  Asi tu decides cuando vaciar esa carpeta para recuperar los GB en cada dispositivo.
- Por defecto corre en modo simulacion (--dry-run). Usa --ejecutar para aplicar.
"""

from __future__ import annotations

import argparse
import os
import posixpath
import shlex
import shutil
from collections import defaultdict
from pathlib import Path

from common import (
    append_history,
    format_bytes,
    init_db,
    load_config,
    run_adb,
    safe_unique_dest,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Mueve archivos ya respaldados y verificados a _LISTO_PARA_BORRAR.")
    parser.add_argument(
        "--ejecutar",
        action="store_true",
        help="Aplica los movimientos a _LISTO_PARA_BORRAR. Sin esta bandera solo simula (--dry-run).",
    )
    parser.add_argument(
        "--solo-fuente",
        type=str,
        default=None,
        help="Limitar a una fuente (ej. laptop, disco_1tb, android_celular_...).",
    )
    args = parser.parse_args()

    cfg = load_config()
    conn = init_db()
    dry_run = not args.ejecutar

    adb_path = cfg.get("adb_path")
    serial_map = {
        d["source_id"]: d["serial"]
        for d in cfg.get("android_dispositivos", [])
        if d.get("habilitado")
    }

    print("=" * 72)
    print(f"  PASO 5: LIBERAR ESPACIO VERIFICADO ({'SIMULACION DRY-RUN' if dry_run else 'EJECUCION REAL'})")
    print("=" * 72)

    rows = conn.execute(
        """
        SELECT * FROM files
        WHERE status IN ('VERIFIED_READY_TO_FREE', 'VERIFIED_DUPLICATE_ON_ANDROID')
          AND dest_path IS NOT NULL
        """
    ).fetchall()

    staged_cnt: dict[str, int] = defaultdict(int)
    staged_bytes: dict[str, int] = defaultdict(int)
    skipped_unverified = 0
    errors = 0

    for r in rows:
        row = dict(r)
        src_id = row["source_id"]
        src_type = row["source_type"]
        if args.solo_fuente and src_id != args.solo_fuente:
            continue

        # Doble candado de seguridad: comprobar que la copia verificada en destino EXISTE
        backup_path = Path(row["dest_path"])
        if not backup_path.is_file() or backup_path.stat().st_size != row["size_bytes"]:
            skipped_unverified += 1
            continue

        if src_type.startswith("android_"):
            serial = serial_map.get(src_id)
            if not adb_path or not serial:
                continue
            rel_clean = row["rel_path"].lstrip("/")
            remote_dest = posixpath.join("/sdcard/_LISTO_PARA_BORRAR", rel_clean)
            remote_parent = posixpath.dirname(remote_dest)

            if dry_run:
                staged_cnt[src_id] += 1
                staged_bytes[src_id] += row["size_bytes"]
            else:
                cmd = f"mkdir -p {shlex.quote(remote_parent)} && mv -n {shlex.quote(row['abs_path'])} {shlex.quote(remote_dest)}"
                proc = run_adb(adb_path, ["shell", cmd], serial=serial, timeout=60)
                if proc.returncode == 0:
                    append_history("ANDROID_STAGE_FREE", row["abs_path"], remote_dest, {"source_id": src_id})
                    conn.execute("UPDATE files SET status='STAGED_FOR_DELETE' WHERE id=?", (row["id"],))
                    staged_cnt[src_id] += 1
                    staged_bytes[src_id] += row["size_bytes"]
                else:
                    errors += 1
        else:
            src_p = Path(row["abs_path"])
            if not src_p.is_file():
                continue
            anchor = src_p.anchor
            dest_root = Path(anchor) / "_LISTO_PARA_BORRAR" if anchor else src_p.parent / "_LISTO_PARA_BORRAR"
            dest_p = safe_unique_dest(dest_root / row["rel_path"].lstrip("\\/"))

            if dry_run:
                staged_cnt[src_id] += 1
                staged_bytes[src_id] += row["size_bytes"]
            else:
                try:
                    dest_p.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src_p), str(dest_p))
                    append_history("LOCAL_STAGE_FREE", str(src_p), str(dest_p), {"source_id": src_id, "file_id": row["id"]})
                    conn.execute("UPDATE files SET status='STAGED_FOR_DELETE' WHERE id=?", (row["id"],))
                    staged_cnt[src_id] += 1
                    staged_bytes[src_id] += row["size_bytes"]
                except OSError:
                    errors += 1

    if not dry_run:
        conn.commit()

    print("\nEspacio listo para liberar por dispositivo (-> _LISTO_PARA_BORRAR):")
    tot_c, tot_b = 0, 0
    for src, c in sorted(staged_cnt.items(), key=lambda x: staged_bytes[x[0]], reverse=True):
        b = staged_bytes[src]
        tot_c += c
        tot_b += b
        print(f"  - {src:<26}: {c:>8,} archivos | {format_bytes(b)}")
    print(f"  TOTAL: {tot_c:,} archivos | {format_bytes(tot_b)}")

    if skipped_unverified:
        print(
            f"\n[PROTECCION] {skipped_unverified:,} archivos fueron omitidos porque su disco de respaldo "
            "no estaba conectado o la copia destino no coincidio."
        )
    if errors:
        print(f"[AVISO] Errores al mover: {errors:,}")

    if dry_run:
        print("\n[MODO SIMULACION] Ningun archivo fue movido.")
        print("Para ejecutar realmente: python 05_liberar_espacio_verificado.py --ejecutar")
    else:
        print("\n[OK] Archivos verificados movidos a _LISTO_PARA_BORRAR.")
        print("     Cuando confirmes que todo abre bien en tus discos externos, elimina manualmente")
        print("     la carpeta _LISTO_PARA_BORRAR en cada dispositivo para recuperar el espacio.")


if __name__ == "__main__":
    main()
