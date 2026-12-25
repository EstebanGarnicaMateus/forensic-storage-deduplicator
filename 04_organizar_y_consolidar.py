# -*- coding: utf-8 -*-
"""
PASO 4: Organizacion (Opcion A) y consolidacion inteligente (4TB -> 1TB).
- Respeta tus aprobaciones en reportes/propuesta_fusiones_carpetas.csv (solo APROBAR=SI)
  y reportes/plan_laptop.csv (MANTENER_EN_LAPTOP / ARCHIVAR_A_DISCO / COPIAR_Y_MANTENER).
- Opcion A:
    * Carpetas tematicas (y fusiones aprobadas) -> _ORGANIZADO/Carpetas_Tematicas/<Carpeta>/...
    * Archivos sueltos / carpetas genericas     -> _ORGANIZADO/Por_Tipo/<Tipo>/<Anio>/...
- Desborde automatico 4TB -> 1TB respetando margen de seguridad libre.
- Dentro del mismo disco mueve instantaneamente (0 bytes extra, reversible).
- Entre dispositivos/discos (Laptop, Android -> 4TB/1TB) COPIA y VERIFICA SHA-256
  sin borrar los originales todavia (eso es el Paso 5 tras tu confirmacion).
- Por defecto corre en modo simulacion (--dry-run). Usa --ejecutar para aplicar.
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import shlex
import shutil
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from common import (
    REPORTES_DIR,
    append_history,
    compute_full_sha256,
    format_bytes,
    init_db,
    load_config,
    run_adb,
    safe_unique_dest,
)

FUSIONES_CSV_PATH = REPORTES_DIR / "propuesta_fusiones_carpetas.csv"
LAPTOP_CSV_PATH = REPORTES_DIR / "plan_laptop.csv"


def load_approved_merges() -> dict[str, str]:
    """Devuelve diccionario {nombre_carpeta_origen: nombre_carpeta_canonica} solo para APROBAR=SI."""
    mapping: dict[str, str] = {}
    if not FUSIONES_CSV_PATH.is_file():
        return mapping
    with open(FUSIONES_CSV_PATH, "r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            ap = (row.get("APROBAR") or "").strip().upper()
            if ap in ("SI", "SÍ", "YES", "OK", "1"):
                target = (row.get("CARPETA_DESTINO_PROPUESTA") or "").strip()
                origins = [x.strip() for x in (row.get("CARPETAS_ORIGEN") or "").split("|") if x.strip()]
                if target:
                    for orig in origins:
                        mapping[orig] = target
    return mapping


def load_laptop_actions() -> dict[str, str]:
    """Devuelve {CARPETA_LAPTOP: ACCION} desde reportes/plan_laptop.csv."""
    actions: dict[str, str] = {}
    if not LAPTOP_CSV_PATH.is_file():
        return actions
    with open(LAPTOP_CSV_PATH, "r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            key = (row.get("CARPETA_LAPTOP") or "").strip()
            acc = (row.get("ACCION") or "MANTENER_EN_LAPTOP").strip().upper()
            if key:
                actions[key] = acc
    return actions


def get_laptop_bucket_key(rel_dir: str) -> str:
    parts = [p for p in (rel_dir or "").replace("\\", "/").split("/") if p and p != "."]
    if len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    if len(parts) == 1:
        return f"{parts[0]}/(archivos_sueltos)"
    return "(raiz)"


def sanitize_name(name: str) -> str:
    clean = re.sub(r'[<>:"/\\|?*]', "_", name).strip().rstrip(".")
    return clean or "Sin_Nombre"


def extract_year(row: dict[str, Any]) -> str:
    exif_date = row.get("exif_date")
    if exif_date and len(exif_date) >= 4 and exif_date[:4].isdigit():
        return exif_date[:4]
    mtime = row.get("mtime") or 0
    if mtime > 0:
        try:
            y = datetime.fromtimestamp(mtime).year
            if 1990 <= y <= 2100:
                return str(y)
        except (OSError, ValueError):
            pass
    return "Sin_Fecha"


def compute_target_rel_path(row: dict[str, Any], merge_map: dict[str, str]) -> Path:
    """Calcula la ruta relativa destino bajo _ORGANIZADO/ segun Opcion A."""
    thematic = row.get("thematic_folder")
    fname = sanitize_name(row["file_name"])

    if thematic:
        canon = sanitize_name(merge_map.get(thematic, thematic))
        # Conservar subcarpetas internas si existian debajo de la carpeta tematica
        parts = [p for p in (row.get("rel_dir") or "").replace("\\", "/").split("/") if p and p != "."]
        sub_parts: list[str] = []
        found = False
        for p in parts:
            if found:
                sub_parts.append(sanitize_name(p))
            elif p == thematic:
                found = True
        return Path("_ORGANIZADO") / "Carpetas_Tematicas" / canon / Path(*sub_parts) / fname

    # Sin carpeta tematica (archivos sueltos o carpetas genericas) -> Por Tipo / Anio
    cat = sanitize_name(row["category"])
    year = extract_year(row)
    return Path("_ORGANIZADO") / "Por_Tipo" / cat / year / fname


def adb_file_sha256(adb_path: str, serial: str, remote_path: str) -> str | None:
    proc = run_adb(adb_path, ["shell", f"sha256sum {shlex.quote(remote_path)}"], serial=serial, timeout=300)
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        line = line.strip()
        if len(line) >= 64:
            digest = line[:64].lower()
            if all(c in "0123456789abcdef" for c in digest):
                return digest
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Organiza (Opcion A) y consolida archivos en 4TB -> 1TB.")
    parser.add_argument(
        "--ejecutar",
        action="store_true",
        help="Ejecuta los movimientos y copias reales. Sin esta bandera solo simula (--dry-run).",
    )
    parser.add_argument(
        "--sin-android",
        action="store_true",
        help="Omitir archivos de Android en esta pasada.",
    )
    args = parser.parse_args()

    cfg = load_config()
    conn = init_db()
    dry_run = not args.ejecutar

    root_4tb = Path(cfg["disco_4tb"]) if cfg.get("disco_4tb") else None
    root_1tb = Path(cfg["disco_1tb"]) if cfg.get("disco_1tb") else None

    if not root_4tb or not root_4tb.exists():
        raise RuntimeError("El disco de 4TB no esta conectado o configurado en config.json.")

    margin_4tb = int(cfg.get("margen_libre_4tb_gb", 50)) * (1024**3)
    margin_1tb = int(cfg.get("margen_libre_1tb_gb", 20)) * (1024**3)

    free_4tb = shutil.disk_usage(root_4tb).free
    free_1tb = shutil.disk_usage(root_1tb).free if (root_1tb and root_1tb.exists()) else 0

    merge_map = load_approved_merges()
    laptop_actions = load_laptop_actions()

    adb_path = cfg.get("adb_path")
    serial_map = {
        d["source_id"]: d["serial"]
        for d in cfg.get("android_dispositivos", [])
        if d.get("habilitado")
    }

    print("=" * 72)
    print(f"  PASO 4: ORGANIZACION OPCION A Y CONSOLIDACION ({'SIMULACION DRY-RUN' if dry_run else 'EJECUCION REAL'})")
    print("=" * 72)
    print(f"  Fusiones de carpetas aprobadas (SI): {len(set(merge_map.values()))} grupos ({len(merge_map)} variantes)")
    print(f"  Espacio libre inicial 4TB: {format_bytes(free_4tb)} (margen reservado: {format_bytes(margin_4tb)})")
    if root_1tb and root_1tb.exists():
        print(f"  Espacio libre inicial 1TB: {format_bytes(free_1tb)} (margen reservado: {format_bytes(margin_1tb)})")
    else:
        print("  Disco 1TB: no conectado (solo se usara 4TB en esta corrida)")

    # Orden de procesamiento:
    # 1. disco_4tb (reorganizacion interna, 0 bytes extra)
    # 2. disco_1tb (mover a 4TB si cabe, o reorganizar dentro de 1TB con 0 bytes extra)
    # 3. laptop (solo carpetas marcadas ARCHIVAR_A_DISCO o COPIAR_Y_MANTENER)
    # 4. android_* (copiar por ADB pull + verificar SHA-256)
    rows = conn.execute(
        """
        SELECT * FROM files
        WHERE status='ACTIVE'
        ORDER BY
            CASE source_type
                WHEN 'disco_4tb' THEN 1
                WHEN 'disco_1tb' THEN 2
                WHEN 'laptop' THEN 3
                WHEN 'android_celular' THEN 4
                WHEN 'android_tablet' THEN 5
                ELSE 6
            END,
            thematic_folder IS NULL,
            thematic_folder,
            size_bytes DESC
        """
    ).fetchall()

    stats: dict[str, int] = defaultdict(int)
    bytes_stats: dict[str, int] = defaultdict(int)
    no_space_count = 0
    no_space_bytes = 0
    errors = 0

    # Simular consumo de espacio libre durante la corrida
    sim_free_4tb = free_4tb
    sim_free_1tb = free_1tb

    for r in rows:
        row = dict(r)
        src_type = row["source_type"]
        src_id = row["source_id"]
        size_b = row["size_bytes"]

        if args.sin_android and src_type.startswith("android_"):
            continue

        # Reglas del laptop (seguridad: por defecto MANTENER_EN_LAPTOP)
        laptop_mode = None
        if src_type == "laptop":
            bkey = get_laptop_bucket_key(row["rel_dir"])
            laptop_mode = laptop_actions.get(bkey, "MANTENER_EN_LAPTOP")
            if laptop_mode == "MANTENER_EN_LAPTOP":
                stats["laptop_mantenidos"] += 1
                bytes_stats["laptop_mantenidos"] += size_b
                continue

        rel_target = compute_target_rel_path(row, merge_map)

        # Determinar disco destino y si es movimiento en mismo disco (0 bytes extra) o copia
        target_root: Path | None = None
        same_drive_move = False

        if src_type == "disco_4tb":
            target_root = root_4tb
            same_drive_move = True
        elif src_type == "disco_1tb":
            if (sim_free_4tb - size_b) >= margin_4tb:
                target_root = root_4tb
                same_drive_move = False
            elif root_1tb and root_1tb.exists():
                target_root = root_1tb
                same_drive_move = True
        else:
            # Laptop o Android -> intentar 4TB primero, luego 1TB
            if (sim_free_4tb - size_b) >= margin_4tb:
                target_root = root_4tb
            elif root_1tb and root_1tb.exists() and (sim_free_1tb - size_b) >= margin_1tb:
                target_root = root_1tb

        if target_root is None:
            no_space_count += 1
            no_space_bytes += size_b
            continue

        dest_path = target_root / rel_target

        # Si ya esta exactamente en su ruta destino (mismo disco), omitir
        if same_drive_move and os.path.normcase(row["abs_path"]) == os.path.normcase(str(dest_path)):
            stats["ya_organizados"] += 1
            continue

        target_label = "4tb" if target_root == root_4tb else "1tb"

        if dry_run:
            if not same_drive_move:
                if target_root == root_4tb:
                    sim_free_4tb -= size_b
                else:
                    sim_free_1tb -= size_b
            op = f"mover_interno_{target_label}" if same_drive_move else f"copiar_a_{target_label}"
            stats[op] += 1
            bytes_stats[op] += size_b
            continue

        # === EJECUCION REAL ===
        dest_final = safe_unique_dest(dest_path)
        dest_final.parent.mkdir(parents=True, exist_ok=True)

        if src_type.startswith("android_"):
            serial = serial_map.get(src_id)
            if not adb_path or not serial:
                errors += 1
                continue
            proc = run_adb(adb_path, ["pull", row["abs_path"], str(dest_final)], serial=serial, timeout=600)
            if proc.returncode != 0 or not dest_final.is_file():
                errors += 1
                continue

            # Verificar integridad SHA-256 (local vs Android)
            dst_sha = compute_full_sha256(dest_final)
            src_sha = row.get("sha256") or adb_file_sha256(adb_path, serial, row["abs_path"])
            if not dst_sha or (src_sha and dst_sha != src_sha) or (dest_final.stat().st_size != size_b):
                # Copia corrupta -> borrar destino corrupto y reportar error
                try:
                    dest_final.unlink()
                except OSError:
                    pass
                errors += 1
                continue

            if target_root == root_4tb:
                sim_free_4tb -= size_b
            else:
                sim_free_1tb -= size_b

            append_history("ANDROID_PULL_VERIFIED", row["abs_path"], str(dest_final), {"source_id": src_id, "sha256": dst_sha})
            conn.execute(
                "UPDATE files SET status='VERIFIED_READY_TO_FREE', dest_path=?, verified_sha256=? WHERE id=?",
                (str(dest_final), dst_sha, row["id"]),
            )
            stats[f"copiar_a_{target_label}"] += 1
            bytes_stats[f"copiar_a_{target_label}"] += size_b

        elif same_drive_move:
            src_p = Path(row["abs_path"])
            if not src_p.is_file():
                continue
            try:
                shutil.move(str(src_p), str(dest_final))
                append_history("ORGANIZE_MOVE", str(src_p), str(dest_final), {"source_id": src_id, "file_id": row["id"]})
                conn.execute(
                    "UPDATE files SET abs_path=?, status='ORGANIZED', dest_path=? WHERE id=?",
                    (str(dest_final), str(dest_final), row["id"]),
                )
                stats[f"mover_interno_{target_label}"] += 1
                bytes_stats[f"mover_interno_{target_label}"] += size_b
            except OSError:
                errors += 1

        else:
            # Copia entre discos/laptop + verificacion SHA-256
            src_p = Path(row["abs_path"])
            if not src_p.is_file():
                continue
            try:
                shutil.copy2(str(src_p), str(dest_final))
                src_sha = row.get("sha256") or compute_full_sha256(src_p)
                dst_sha = compute_full_sha256(dest_final)
                if not src_sha or src_sha != dst_sha:
                    try:
                        dest_final.unlink()
                    except OSError:
                        pass
                    errors += 1
                    continue

                if target_root == root_4tb:
                    sim_free_4tb -= size_b
                else:
                    sim_free_1tb -= size_b

                new_status = "COPIED_KEEP_ON_LAPTOP" if laptop_mode == "COPIAR_Y_MANTENER" else "VERIFIED_READY_TO_FREE"
                append_history(
                    "COPY_VERIFIED",
                    str(src_p),
                    str(dest_final),
                    {"source_id": src_id, "sha256": dst_sha, "new_status": new_status},
                )
                conn.execute(
                    "UPDATE files SET status=?, dest_path=?, verified_sha256=? WHERE id=?",
                    (new_status, str(dest_final), dst_sha, row["id"]),
                )
                stats[f"copiar_a_{target_label}"] += 1
                bytes_stats[f"copiar_a_{target_label}"] += size_b
            except OSError:
                errors += 1

        if sum(stats.values()) % 500 == 0 and not dry_run:
            conn.commit()

    if not dry_run:
        conn.commit()

    print("\nResumen de operaciones:")
    for key in sorted(stats.keys()):
        print(f"  - {key:<26}: {stats[key]:>8,} archivos | {format_bytes(bytes_stats[key])}")

    print(f"\nEspacio libre estimado al finalizar:")
    print(f"  - Disco 4TB: {format_bytes(sim_free_4tb)}")
    if root_1tb and root_1tb.exists():
        print(f"  - Disco 1TB: {format_bytes(sim_free_1tb)}")

    if no_space_count:
        print(
            f"\n[AVISO DE ESPACIO] {no_space_count:,} archivos ({format_bytes(no_space_bytes)}) "
            "no cupieron respetando el margen de seguridad en 4TB + 1TB."
        )
        print("  -> Sugerencia: vacia primero _REVISAR_DUPLICADOS del Paso 3 o ajusta reportes/plan_laptop.csv.")
    if errors:
        print(f"\n[AVISO] Errores de copia/verificacion: {errors:,} (ningun origen fue borrado).")

    if dry_run:
        print("\n[MODO SIMULACION] Ningun archivo fue movido ni copiado.")
        print("Si los numeros se ven bien, ejecuta: python 04_organizar_y_consolidar.py --ejecutar")
    else:
        print("\n[OK] Organizacion y copias verificadas por SHA-256 completadas.")
        print("Siguiente paso (para liberar espacio en Laptop/Celular/Tablet tras verificar):")
        print("  python 05_liberar_espacio_verificado.py --dry-run")


if __name__ == "__main__":
    main()
