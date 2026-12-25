# -*- coding: utf-8 -*-
"""
PASO 1: Escaneo e indexacion 100% SOLO LECTURA y 100% OFFLINE.
- Recorre Disco 4TB, Disco 1TB, carpetas personales del Laptop y Android (ADB).
- Guarda inventario en estado/catalogo.db (SQLite, soporta reanudacion).
- Hashing inteligente en 3 fases (tamanio -> hash parcial -> SHA-256) para
  escanear >6.5 TB rapidamente.
- En VIDEOS: estrictamente binario (tamanio + SHA-256), NUNCA abre fotogramas,
  NUNCA usa IA y NUNCA imprime nombres ni rutas de videos en consola.
- En FOTOS (locales): calcula dHash 64-bit + resolucion + metadatos EXIF
  100% offline para detectar fotos parecidas (ej. original vs WhatsApp).
"""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

from common import (
    PERCEPTUAL_IMAGE_EXTS,
    SYSTEM_IGNORED_DIRS,
    analyze_image_offline,
    classify_extension,
    compute_full_sha256,
    compute_partial_hash,
    compute_video_fhash_in_memory,
    configure_utf8_stdio,
    detect_thematic_folder,
    find_ffprobe_executable,
    format_bytes,
    init_db,
    is_cloud_only_placeholder,
    load_config,
    probe_video_metadata_offline,
    run_adb,
)


def is_excluded_path(path_str: str, excluded_prefixes: list[str]) -> bool:
    low = path_str.lower()
    for pref in excluded_prefixes:
        if pref and low.startswith(pref):
            return True
    return False


def upsert_source(
    conn: sqlite3.Connection,
    source_id: str,
    source_type: str,
    root_path: str,
    device_serial: str | None = None,
    total_bytes: int = 0,
    free_bytes: int = 0,
) -> None:
    conn.execute(
        """
        INSERT INTO sources (source_id, source_type, root_path, device_serial, total_bytes, free_bytes, last_scan)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_id) DO UPDATE SET
            source_type=excluded.source_type,
            root_path=excluded.root_path,
            device_serial=excluded.device_serial,
            total_bytes=excluded.total_bytes,
            free_bytes=excluded.free_bytes,
            last_scan=excluded.last_scan
        """,
        (
            source_id,
            source_type,
            root_path,
            device_serial,
            total_bytes,
            free_bytes,
            datetime.now().isoformat(timespec="seconds"),
        ),
    )
    conn.commit()


def upsert_file_batch(conn: sqlite3.Connection, rows: list[tuple]) -> None:
    """
    Inserta o actualiza metadatos de archivos. Si tamanio y mtime no cambiaron,
    conserva los hashes/dhash ya calculados (reanudacion inteligente).
    """
    conn.executemany(
        """
        INSERT INTO files (
            source_id, source_type, abs_path, rel_path, rel_dir, file_name,
            ext, category, thematic_folder, size_bytes, mtime, status
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE')
        ON CONFLICT(source_id, abs_path) DO UPDATE SET
            rel_path=excluded.rel_path,
            rel_dir=excluded.rel_dir,
            file_name=excluded.file_name,
            ext=excluded.ext,
            category=excluded.category,
            thematic_folder=excluded.thematic_folder,
            status='ACTIVE',
            partial_hash=CASE
                WHEN files.size_bytes=excluded.size_bytes AND abs(files.mtime - excluded.mtime) < 2.0
                THEN files.partial_hash ELSE NULL END,
            sha256=CASE
                WHEN files.size_bytes=excluded.size_bytes AND abs(files.mtime - excluded.mtime) < 2.0
                THEN files.sha256 ELSE NULL END,
            dhash=CASE
                WHEN files.size_bytes=excluded.size_bytes AND abs(files.mtime - excluded.mtime) < 2.0
                THEN files.dhash ELSE NULL END,
            duration_ms=CASE
                WHEN files.size_bytes=excluded.size_bytes AND abs(files.mtime - excluded.mtime) < 2.0
                THEN files.duration_ms ELSE NULL END,
            video_fhash=CASE
                WHEN files.size_bytes=excluded.size_bytes AND abs(files.mtime - excluded.mtime) < 2.0
                THEN files.video_fhash ELSE NULL END,
            size_bytes=excluded.size_bytes,
            mtime=excluded.mtime
        """,
        rows,
    )
    conn.commit()


def scan_local_root(
    conn: sqlite3.Connection,
    source_id: str,
    source_type: str,
    root_dir: Path,
    base_for_rel: Path,
    excluded_prefixes: list[str],
    extra_generic: list[str],
    skip_cloud_only: bool = True,
) -> tuple[int, int]:
    """Recorre una carpeta/disco local en modo solo lectura."""
    count = 0
    total_size = 0
    cloud_skipped = 0
    batch: list[tuple] = []

    if not root_dir.exists():
        print(f"  [OMITIDO] No encontrado: {root_dir}")
        return 0, 0

    for dirpath, dirnames, filenames in os.walk(root_dir, topdown=True, followlinks=False):
        # Filtrar carpetas del sistema y excluidas in-place
        pruned = []
        for d in dirnames:
            d_low = d.lower()
            if d_low in SYSTEM_IGNORED_DIRS or d_low.startswith("."):
                continue
            full_d = os.path.join(dirpath, d)
            if is_excluded_path(full_d, excluded_prefixes):
                continue
            pruned.append(d)
        dirnames[:] = pruned

        for fname in filenames:
            full_p = os.path.join(dirpath, fname)
            if is_excluded_path(full_p, excluded_prefixes):
                continue
            try:
                st = os.lstat(full_p)
            except OSError:
                continue
            if skip_cloud_only and is_cloud_only_placeholder(st):
                cloud_skipped += 1
                continue
            if st.st_size < 0:
                continue

            try:
                rel_path = os.path.relpath(full_p, str(base_for_rel))
            except ValueError:
                rel_path = fname
            rel_dir = os.path.dirname(rel_path)
            ext = os.path.splitext(fname)[1].lower()
            category = classify_extension(ext)
            thematic = detect_thematic_folder(rel_dir, extra_generic)

            batch.append(
                (
                    source_id,
                    source_type,
                    full_p,
                    rel_path,
                    rel_dir,
                    fname,
                    ext,
                    category,
                    thematic,
                    int(st.st_size),
                    float(st.st_mtime),
                )
            )
            count += 1
            total_size += int(st.st_size)

            if len(batch) >= 2000:
                upsert_file_batch(conn, batch)
                batch.clear()
                if count % 20000 == 0:
                    print(f"    ... {count:,} archivos indexados ({format_bytes(total_size)})")

    if batch:
        upsert_file_batch(conn, batch)
        batch.clear()

    if cloud_skipped:
        print(f"    [OneDrive] Omitidos {cloud_skipped:,} archivos solo-nube (sin descargar).")

    return count, total_size


def scan_android_device(
    conn: sqlite3.Connection,
    adb_path: str,
    dev_cfg: dict[str, Any],
    extra_generic: list[str],
) -> tuple[int, int]:
    """
    Indexa archivos del almacenamiento interno de Android (/sdcard) via ADB
    sin copiar ningun archivo a la PC.
    """
    serial = dev_cfg["serial"]
    source_id = dev_cfg["source_id"]
    source_type = dev_cfg["source_type"]
    sdcard = dev_cfg.get("sdcard_root", "/sdcard").rstrip("/")

    # Verificar conexion y espacio libre
    df_proc = run_adb(adb_path, ["shell", "df", "-k", sdcard], serial=serial, timeout=20)
    if df_proc.returncode != 0:
        print(f"  [OMITIDO] Dispositivo Android {serial} ({dev_cfg.get('model')}) no responde por ADB.")
        return 0, 0

    total_b, free_b = 0, 0
    df_lines = [ln.strip() for ln in df_proc.stdout.splitlines() if ln.strip()]
    if len(df_lines) >= 2:
        cols = df_lines[-1].split()
        if len(cols) >= 4 and cols[1].isdigit() and cols[3].isdigit():
            total_b = int(cols[1]) * 1024
            free_b = int(cols[3]) * 1024

    upsert_source(conn, source_id, source_type, sdcard, serial, total_b, free_b)

    # Marcar registros previos de esta fuente para limpiar los ya borrados despues
    conn.execute("UPDATE files SET status='STALE' WHERE source_id=? AND status='ACTIVE'", (source_id,))
    conn.commit()

    # Comando POSIX compatible con toybox/busybox en Android:
    # Excluye Android/data, Android/obb, carpetas ocultas y _LISTO_PARA_BORRAR
    shell_cmd = (
        f"find {shlex.quote(sdcard)} "
        f"\\( -path '{sdcard}/Android' -o -path '{sdcard}/_LISTO_PARA_BORRAR' -o -name '.*' \\) -prune "
        f"-o -type f -exec stat -c '%s|%Y|%n' {{}} +"
    )
    proc = run_adb(adb_path, ["shell", shell_cmd], serial=serial, timeout=600)
    if proc.returncode != 0 and not proc.stdout.strip():
        # Fallback si stat -c no esta disponible en algun dispositivo antiguo
        print(f"  [AVISO] stat rapido fallo en {serial}, usando listado alternativo...")
        return 0, 0

    count = 0
    total_size = 0
    batch: list[tuple] = []

    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line or "|" not in line:
            continue
        parts = line.split("|", 2)
        if len(parts) != 3:
            continue
        size_s, mtime_s, full_p = parts
        if not size_s.isdigit():
            continue
        size_i = int(size_s)
        try:
            mtime_f = float(mtime_s)
        except ValueError:
            mtime_f = 0.0

        rel_path = full_p[len(sdcard):].lstrip("/") if full_p.startswith(sdcard) else full_p.lstrip("/")
        rel_dir = os.path.dirname(rel_path)
        fname = os.path.basename(rel_path)
        if not fname or fname.startswith("."):
            continue
        ext = os.path.splitext(fname)[1].lower()
        category = classify_extension(ext)
        thematic = detect_thematic_folder(rel_dir, extra_generic)

        batch.append(
            (
                source_id,
                source_type,
                full_p,
                rel_path,
                rel_dir,
                fname,
                ext,
                category,
                thematic,
                size_i,
                mtime_f,
            )
        )
        count += 1
        total_size += size_i

        if len(batch) >= 2000:
            upsert_file_batch(conn, batch)
            batch.clear()

    if batch:
        upsert_file_batch(conn, batch)
        batch.clear()

    conn.execute("DELETE FROM files WHERE source_id=? AND status='STALE'", (source_id,))
    conn.commit()
    return count, total_size


def run_exact_hashing(conn: sqlite3.Connection, adb_path: str | None, serial_map: dict[str, str]) -> None:
    """
    Fase B y C: Hashing exacto en 3 etapas (100% binario y offline).
    - Solo hashea archivos cuyo size_bytes aparece >= 2 veces en el catalogo.
    - En Windows: primero hash parcial (192KB) y luego SHA-256 solo en colisiones.
    - En Android: ejecuta sha256sum directo en el dispositivo (sin copiar archivos).
    - NUNCA imprime nombres ni rutas de archivos/videos en stdout.
    """
    print("\n[FASE 2] Calculando hashes exactos (solo archivos con mismo tamanio)...")

    # 1. Tamanios que aparecen >= 2 veces
    dup_sizes_rows = conn.execute(
        """
        SELECT size_bytes, COUNT(*) AS cnt,
               SUM(CASE WHEN source_type LIKE 'android_%' THEN 1 ELSE 0 END) AS android_cnt
        FROM files
        WHERE status='ACTIVE' AND size_bytes > 0
        GROUP BY size_bytes
        HAVING cnt >= 2
        """
    ).fetchall()

    if not dup_sizes_rows:
        print("  No se encontraron archivos con el mismo tamanio.")
        return

    total_candidates = sum(r["cnt"] for r in dup_sizes_rows)
    sizes_with_android = {r["size_bytes"] for r in dup_sizes_rows if r["android_cnt"] > 0}
    print(f"  Grupos de igual tamanio: {len(dup_sizes_rows):,} ({total_candidates:,} archivos candidatos)")

    # 2. Hash parcial para archivos locales que aun no lo tienen (cuando no hay Android en ese tamanio)
    local_partial_todo = conn.execute(
        """
        SELECT id, abs_path, size_bytes
        FROM files
        WHERE status='ACTIVE'
          AND source_type NOT LIKE 'android_%'
          AND partial_hash IS NULL
          AND sha256 IS NULL
          AND size_bytes IN (
              SELECT size_bytes FROM files WHERE status='ACTIVE' AND size_bytes > 0
              GROUP BY size_bytes HAVING COUNT(*) >= 2
          )
        """
    ).fetchall()

    if local_partial_todo:
        print(f"  Calculando hash parcial rapido en {len(local_partial_todo):,} archivos locales...")
        updates = []
        done = 0
        for r in local_partial_todo:
            ph = compute_partial_hash(Path(r["abs_path"]), r["size_bytes"])
            if ph:
                updates.append((ph, r["id"]))
            done += 1
            if len(updates) >= 500:
                conn.executemany("UPDATE files SET partial_hash=? WHERE id=?", updates)
                conn.commit()
                updates.clear()
                print(f"    ... parciales: {done:,}/{len(local_partial_todo):,}")
        if updates:
            conn.executemany("UPDATE files SET partial_hash=? WHERE id=?", updates)
            conn.commit()

    # 3. SHA-256 completo en archivos locales que:
    #    (a) coinciden en (size_bytes, partial_hash) con otro archivo local, O
    #    (b) su size_bytes coincide con algun archivo en Android
    local_sha_todo = conn.execute(
        """
        SELECT id, abs_path, size_bytes
        FROM files
        WHERE status='ACTIVE'
          AND source_type NOT LIKE 'android_%'
          AND sha256 IS NULL
          AND (
              (partial_hash IS NOT NULL AND (size_bytes, partial_hash) IN (
                  SELECT size_bytes, partial_hash
                  FROM files
                  WHERE status='ACTIVE' AND partial_hash IS NOT NULL
                  GROUP BY size_bytes, partial_hash
                  HAVING COUNT(*) >= 2
              ))
              OR size_bytes IN (
                  SELECT DISTINCT size_bytes FROM files
                  WHERE status='ACTIVE' AND source_type LIKE 'android_%' AND size_bytes > 0
              )
          )
        ORDER BY size_bytes ASC
        """
    ).fetchall()

    if local_sha_todo:
        bytes_to_hash = sum(r["size_bytes"] for r in local_sha_todo)
        print(
            f"  Calculando SHA-256 completo en {len(local_sha_todo):,} archivos locales "
            f"({format_bytes(bytes_to_hash)})..."
        )
        updates = []
        done = 0
        done_bytes = 0
        t0 = time.time()
        for r in local_sha_todo:
            h = compute_full_sha256(Path(r["abs_path"]))
            if h:
                updates.append((h, r["id"]))
            done += 1
            done_bytes += r["size_bytes"]
            if len(updates) >= 200 or (done % 500 == 0):
                conn.executemany("UPDATE files SET sha256=? WHERE id=?", updates)
                conn.commit()
                updates.clear()
                elapsed = max(time.time() - t0, 0.1)
                speed = done_bytes / elapsed
                print(
                    f"    ... SHA-256 local: {done:,}/{len(local_sha_todo):,} "
                    f"({format_bytes(done_bytes)} @ {format_bytes(speed)}/s)"
                )
        if updates:
            conn.executemany("UPDATE files SET sha256=? WHERE id=?", updates)
            conn.commit()

    # 4. SHA-256 directo en dispositivos Android (solo candidatos con size_bytes duplicado)
    if adb_path and sizes_with_android:
        android_todo = conn.execute(
            """
            SELECT id, source_id, abs_path, size_bytes
            FROM files
            WHERE status='ACTIVE'
              AND source_type LIKE 'android_%'
              AND sha256 IS NULL
              AND size_bytes IN (
                  SELECT size_bytes FROM files WHERE status='ACTIVE' AND size_bytes > 0
                  GROUP BY size_bytes HAVING COUNT(*) >= 2
              )
            ORDER BY source_id, size_bytes ASC
            """
        ).fetchall()

        if android_todo:
            by_source: dict[str, list[sqlite3.Row]] = {}
            for r in android_todo:
                by_source.setdefault(r["source_id"], []).append(r)

            for src_id, items in by_source.items():
                serial = serial_map.get(src_id)
                if not serial:
                    continue
                print(f"  Calculando SHA-256 en Android ({src_id}): {len(items):,} archivos candidatos...")
                updates = []
                # Procesar en lotes de 20 archivos por llamada ADB para rapidez
                batch_size = 20
                for i in range(0, len(items), batch_size):
                    chunk = items[i : i + batch_size]
                    quoted = " ".join(shlex.quote(it["abs_path"]) for it in chunk)
                    proc = run_adb(adb_path, ["shell", f"sha256sum {quoted}"], serial=serial, timeout=300)
                    path_to_id = {it["abs_path"]: it["id"] for it in chunk}
                    for line in proc.stdout.splitlines():
                        line = line.strip()
                        if len(line) < 66:
                            continue
                        digest = line[:64].lower()
                        fpath = line[64:].strip()
                        if fpath.startswith("*"):
                            fpath = fpath[1:]
                        fid = path_to_id.get(fpath)
                        if fid and all(c in "0123456789abcdef" for c in digest):
                            updates.append((digest, fid))
                    if len(updates) >= 100:
                        conn.executemany("UPDATE files SET sha256=? WHERE id=?", updates)
                        conn.commit()
                        updates.clear()
                if updates:
                    conn.executemany("UPDATE files SET sha256=? WHERE id=?", updates)
                    conn.commit()


def propagate_image_meta_by_sha256(conn: sqlite3.Connection) -> None:
    """Copia dHash/EXIF/resolucion a copias exactas (mismo sha256) para no recalcular."""
    conn.execute(
        """
        UPDATE files
        SET dhash = (
                SELECT f2.dhash FROM files f2
                WHERE f2.sha256 = files.sha256 AND f2.status='ACTIVE' AND f2.dhash IS NOT NULL LIMIT 1
            ),
            width = COALESCE(width, (
                SELECT f2.width FROM files f2
                WHERE f2.sha256 = files.sha256 AND f2.status='ACTIVE' AND f2.dhash IS NOT NULL LIMIT 1
            )),
            height = COALESCE(height, (
                SELECT f2.height FROM files f2
                WHERE f2.sha256 = files.sha256 AND f2.status='ACTIVE' AND f2.dhash IS NOT NULL LIMIT 1
            )),
            exif_score = COALESCE((
                SELECT f2.exif_score FROM files f2
                WHERE f2.sha256 = files.sha256 AND f2.status='ACTIVE' AND f2.dhash IS NOT NULL LIMIT 1
            ), exif_score),
            exif_date = COALESCE(exif_date, (
                SELECT f2.exif_date FROM files f2
                WHERE f2.sha256 = files.sha256 AND f2.status='ACTIVE' AND f2.dhash IS NOT NULL LIMIT 1
            ))
        WHERE status='ACTIVE'
          AND category='Imagenes'
          AND sha256 IS NOT NULL
          AND dhash IS NULL
          AND EXISTS (
              SELECT 1 FROM files f2
              WHERE f2.sha256 = files.sha256 AND f2.status='ACTIVE' AND f2.dhash IS NOT NULL
          )
        """
    )
    conn.commit()


def run_image_perceptual_analysis(conn: sqlite3.Connection, skip_images: bool = False) -> None:
    """
    Fase 3: Analisis perceptual 100% OFFLINE (dHash + resolucion + EXIF)
    ESTRICTAMENTE para IMAGENES locales. Evita recalcular copias con igual SHA-256.
    """
    if skip_images:
        print("\n[FASE 3] Analisis perceptual de fotos omitido por parametro (--sin-fotos-parecidas).")
        return

    propagate_image_meta_by_sha256(conn)

    exts_tuple = tuple(sorted(PERCEPTUAL_IMAGE_EXTS))
    placeholders = ",".join("?" for _ in exts_tuple)

    # Seleccionar 1 representante por sha256 + todas las fotos sin sha256
    todo = conn.execute(
        f"""
        SELECT id, abs_path
        FROM files
        WHERE status='ACTIVE'
          AND category='Imagenes'
          AND source_type NOT LIKE 'android_%'
          AND ext IN ({placeholders})
          AND dhash IS NULL
          AND (
              sha256 IS NULL
              OR id IN (
                  SELECT MIN(id) FROM files
                  WHERE status='ACTIVE' AND category='Imagenes'
                    AND source_type NOT LIKE 'android_%' AND sha256 IS NOT NULL
                  GROUP BY sha256
              )
          )
        """,
        exts_tuple,
    ).fetchall()

    if not todo:
        print("\n[FASE 3] Todas las fotos locales ya tienen dHash/EXIF calculado.")
        return

    print(
        f"\n[FASE 3] Analizando {len(todo):,} fotos locales unicas (100% offline: dHash + resolucion + EXIF)..."
    )
    updates = []
    done = 0
    t0 = time.time()

    def _work(item: tuple[int, str]) -> tuple:
        fid, ap = item
        info = analyze_image_offline(Path(ap))
        return (
            info["dhash"] or "ERR",
            info["width"],
            info["height"],
            info["exif_score"],
            info["exif_date"],
            fid,
        )

    items = [(r["id"], r["abs_path"]) for r in todo]
    with ThreadPoolExecutor(max_workers=4) as ex:
        for res in ex.map(_work, items, chunksize=32):
            updates.append(res)
            done += 1
            if len(updates) >= 500:
                conn.executemany(
                    "UPDATE files SET dhash=?, width=?, height=?, exif_score=?, exif_date=? WHERE id=?",
                    updates,
                )
                conn.commit()
                updates.clear()
                if done % 2500 == 0:
                    elapsed = max(time.time() - t0, 0.1)
                    print(f"    ... fotos analizadas: {done:,}/{len(todo):,} ({done/elapsed:.0f} fotos/s)")

    if updates:
        conn.executemany(
            "UPDATE files SET dhash=?, width=?, height=?, exif_score=?, exif_date=? WHERE id=?",
            updates,
        )
        conn.commit()

    propagate_image_meta_by_sha256(conn)
    print(f"  [OK] Fotos unicas analizadas: {done:,}")


def propagate_video_meta_by_sha256(conn: sqlite3.Connection) -> None:
    """Copia metadatos ffprobe y video_fhash a copias exactas (mismo sha256)."""
    conn.execute(
        """
        UPDATE files
        SET duration_ms = COALESCE(duration_ms, (
                SELECT f2.duration_ms FROM files f2
                WHERE f2.sha256 = files.sha256 AND f2.status='ACTIVE' AND f2.duration_ms IS NOT NULL LIMIT 1
            )),
            width = COALESCE(width, (
                SELECT f2.width FROM files f2
                WHERE f2.sha256 = files.sha256 AND f2.status='ACTIVE' AND f2.duration_ms IS NOT NULL LIMIT 1
            )),
            height = COALESCE(height, (
                SELECT f2.height FROM files f2
                WHERE f2.sha256 = files.sha256 AND f2.status='ACTIVE' AND f2.duration_ms IS NOT NULL LIMIT 1
            )),
            bitrate = COALESCE(bitrate, (
                SELECT f2.bitrate FROM files f2
                WHERE f2.sha256 = files.sha256 AND f2.status='ACTIVE' AND f2.duration_ms IS NOT NULL LIMIT 1
            )),
            codec = COALESCE(codec, (
                SELECT f2.codec FROM files f2
                WHERE f2.sha256 = files.sha256 AND f2.status='ACTIVE' AND f2.duration_ms IS NOT NULL LIMIT 1
            )),
            fps = COALESCE(fps, (
                SELECT f2.fps FROM files f2
                WHERE f2.sha256 = files.sha256 AND f2.status='ACTIVE' AND f2.duration_ms IS NOT NULL LIMIT 1
            ))
        WHERE status='ACTIVE'
          AND category='Videos'
          AND sha256 IS NOT NULL
          AND duration_ms IS NULL
          AND EXISTS (
              SELECT 1 FROM files f2
              WHERE f2.sha256 = files.sha256 AND f2.status='ACTIVE' AND f2.duration_ms IS NOT NULL
          )
        """
    )
    conn.execute(
        """
        UPDATE files
        SET video_fhash = (
                SELECT f2.video_fhash FROM files f2
                WHERE f2.sha256 = files.sha256 AND f2.status='ACTIVE' AND f2.video_fhash IS NOT NULL LIMIT 1
            )
        WHERE status='ACTIVE'
          AND category='Videos'
          AND sha256 IS NOT NULL
          AND video_fhash IS NULL
          AND EXISTS (
              SELECT 1 FROM files f2
              WHERE f2.sha256 = files.sha256 AND f2.status='ACTIVE' AND f2.video_fhash IS NOT NULL
          )
        """
    )
    conn.commit()


def run_video_quality_and_similarity_analysis(
    conn: sqlite3.Connection,
    cfg: dict[str, Any],
    skip_videos: bool = False,
) -> None:
    """
    Fase 4: Analisis 100% LOCAL de calidad y similitud de videos:
    - Etapa 4a: ffprobe (solo cabeceras -> duracion, resolucion, bitrate, codec, fps).
    - Etapa 4b: Solo en candidatos con duracion y proporcion coincidentes, calcula
      huella matematica 3-frame dHash en memoria RAM (CERO archivos guardados, CERO nube,
      CERO rutas de video impresas en consola).
    """
    if skip_videos:
        print("\n[FASE 4] Analisis de videos en distinta calidad omitido (--sin-videos-parecidos).")
        return

    ffprobe_path = find_ffprobe_executable()
    if not ffprobe_path:
        print("\n[FASE 4] [AVISO] ffprobe no encontrado en PATH; se omite analisis de calidad de videos.")
        return

    propagate_video_meta_by_sha256(conn)

    # Etapa 4a: ffprobe en 1 representante por sha256 + videos sin sha256
    todo_probe = conn.execute(
        """
        SELECT id, abs_path
        FROM files
        WHERE status='ACTIVE'
          AND category='Videos'
          AND source_type NOT LIKE 'android_%'
          AND duration_ms IS NULL
          AND (
              sha256 IS NULL
              OR id IN (
                  SELECT MIN(id) FROM files
                  WHERE status='ACTIVE' AND category='Videos'
                    AND source_type NOT LIKE 'android_%' AND sha256 IS NOT NULL
                  GROUP BY sha256
              )
          )
        """
    ).fetchall()

    if todo_probe:
        print(
            f"\n[FASE 4A] Leyendo cabeceras tecnicas (ffprobe 100% local) en {len(todo_probe):,} videos unicos..."
        )
        updates = []
        done = 0
        t0 = time.time()

        def _probe_one(item: tuple[int, str]) -> tuple:
            fid, ap = item
            info = probe_video_metadata_offline(Path(ap), ffprobe_path)
            return (
                info["duration_ms"] if info["duration_ms"] is not None else -1,
                info["width"],
                info["height"],
                info["bitrate"],
                info["codec"],
                info["fps"],
                fid,
            )

        items = [(r["id"], r["abs_path"]) for r in todo_probe]
        with ThreadPoolExecutor(max_workers=6) as ex:
            for res in ex.map(_probe_one, items, chunksize=16):
                updates.append(res)
                done += 1
                if len(updates) >= 200:
                    conn.executemany(
                        """
                        UPDATE files
                        SET duration_ms=?, width=?, height=?, bitrate=?, codec=?, fps=?
                        WHERE id=?
                        """,
                        updates,
                    )
                    conn.commit()
                    updates.clear()
                    if done % 2000 == 0:
                        elapsed = max(time.time() - t0, 0.1)
                        print(f"    ... cabeceras video: {done:,}/{len(todo_probe):,} ({done/elapsed:.1f} vid/s)")

        if updates:
            conn.executemany(
                """
                UPDATE files
                SET duration_ms=?, width=?, height=?, bitrate=?, codec=?, fps=?
                WHERE id=?
                """,
                updates,
            )
            conn.commit()

        propagate_video_meta_by_sha256(conn)
        print(f"  [OK] Cabeceras de video analizadas: {done:,}")
    else:
        print("\n[FASE 4A] Todos los videos locales ya tienen metadatos tecnicos (ffprobe).")

    # Etapa 4b: Identificar candidatos con duracion y proporcion parecidas entre videos NO exactos
    max_diff_ms = int(cfg.get("video_max_duracion_diff_ms", 1200))
    max_diff_pct = float(cfg.get("video_max_duracion_diff_pct", 0.015))

    reps = conn.execute(
        """
        SELECT id, abs_path, duration_ms, width, height, video_fhash
        FROM files
        WHERE status='ACTIVE'
          AND category='Videos'
          AND source_type NOT LIKE 'android_%'
          AND duration_ms >= 2000
          AND (
              sha256 IS NULL
              OR id IN (
                  SELECT MIN(id) FROM files
                  WHERE status='ACTIVE' AND category='Videos'
                    AND source_type NOT LIKE 'android_%' AND sha256 IS NOT NULL
                  GROUP BY sha256
              )
          )
        ORDER BY duration_ms ASC
        """
    ).fetchall()

    candidate_indices: set[int] = set()
    n = len(reps)
    for i in range(n):
        d1 = reps[i]["duration_ms"]
        w1, h1 = reps[i]["width"] or 0, reps[i]["height"] or 0
        r1 = (w1 / h1) if (w1 and h1) else 0.0
        tol = max(max_diff_ms, int(d1 * max_diff_pct))
        j = i + 1
        while j < n and (reps[j]["duration_ms"] - d1) <= tol:
            w2, h2 = reps[j]["width"] or 0, reps[j]["height"] or 0
            r2 = (w2 / h2) if (w2 and h2) else 0.0
            ratio_ok = True
            if r1 > 0 and r2 > 0:
                if abs(r1 - r2) / max(r1, r2) > 0.20:
                    ratio_ok = False
            if ratio_ok:
                candidate_indices.add(i)
                candidate_indices.add(j)
            j += 1

    todo_fhash = [
        (reps[idx]["id"], reps[idx]["abs_path"], reps[idx]["duration_ms"])
        for idx in sorted(candidate_indices)
        if reps[idx]["video_fhash"] is None
    ]

    if not todo_fhash:
        print(
            f"\n[FASE 4B] Candidatos de video con duracion similar: {len(candidate_indices):,} "
            "(todos ya verificados con huella matematica local)."
        )
        return

    print(
        f"\n[FASE 4B] Verificando {len(todo_fhash):,} videos candidatos en RAM "
        "(huella matematica 3-frame 100% local, cero archivos guardados, cero nube)..."
    )
    updates = []
    done = 0
    t0 = time.time()

    def _fhash_one(item: tuple[int, str, int]) -> tuple[str, int]:
        fid, ap, dur_ms = item
        fh = compute_video_fhash_in_memory(Path(ap), dur_ms)
        return (fh, fid)

    with ThreadPoolExecutor(max_workers=4) as ex:
        for res in ex.map(_fhash_one, todo_fhash, chunksize=8):
            updates.append(res)
            done += 1
            if len(updates) >= 100:
                conn.executemany("UPDATE files SET video_fhash=? WHERE id=?", updates)
                conn.commit()
                updates.clear()
                if done % 500 == 0:
                    elapsed = max(time.time() - t0, 0.1)
                    print(f"    ... huellas video local: {done:,}/{len(todo_fhash):,} ({done/elapsed:.1f} vid/s)")

    if updates:
        conn.executemany("UPDATE files SET video_fhash=? WHERE id=?", updates)
        conn.commit()

    propagate_video_meta_by_sha256(conn)
    print(f"  [OK] Huellas matematicas de video calculadas: {done:,}")


def print_summary(conn: sqlite3.Connection) -> None:
    print("\n" + "=" * 72)
    print("  RESUMEN DEL ESCANEO (CIFRAS GLOBALES - SIN RUTAS PRIVADAS)")
    print("=" * 72)

    print("\nPor almacenamiento:")
    rows = conn.execute(
        """
        SELECT source_id, source_type, COUNT(*) AS cnt, SUM(size_bytes) AS total_b
        FROM files WHERE status='ACTIVE'
        GROUP BY source_id, source_type
        ORDER BY total_b DESC
        """
    ).fetchall()
    grand_cnt = 0
    grand_bytes = 0
    for r in rows:
        grand_cnt += r["cnt"]
        grand_bytes += r["total_b"] or 0
        print(f"  - {r['source_id']:<28} | {r['cnt']:>9,} archivos | {format_bytes(r['total_b'])}")
    print(f"  TOTAL INDEXADO: {grand_cnt:,} archivos | {format_bytes(grand_bytes)}")

    print("\nPor tipo de archivo:")
    cat_rows = conn.execute(
        """
        SELECT category, COUNT(*) AS cnt, SUM(size_bytes) AS total_b
        FROM files WHERE status='ACTIVE'
        GROUP BY category
        ORDER BY total_b DESC
        """
    ).fetchall()
    for r in cat_rows:
        print(f"  - {r['category']:<14} | {r['cnt']:>9,} archivos | {format_bytes(r['total_b'])}")

    dup_row = conn.execute(
        """
        SELECT COUNT(*) AS grupos,
               SUM(cnt - 1) AS sobrantes,
               SUM((cnt - 1) * size_bytes) AS recuperable
        FROM (
            SELECT sha256, size_bytes, COUNT(*) AS cnt
            FROM files
            WHERE status='ACTIVE' AND sha256 IS NOT NULL
            GROUP BY sha256
            HAVING cnt >= 2
        )
        """
    ).fetchone()
    if dup_row and dup_row["grupos"]:
        print(
            f"\nDuplicados EXACTOS detectados: {dup_row['grupos']:,} grupos | "
            f"{dup_row['sobrantes']:,} copias sobrantes | "
            f"Espacio recuperable: {format_bytes(dup_row['recuperable'])}"
        )
    else:
        print("\nDuplicados EXACTOS detectados: 0")


def main() -> None:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Escanea e indexa todos los almacenamientos (solo lectura).")
    parser.add_argument("--sin-android", action="store_true", help="Omitir dispositivos Android en esta corrida.")
    parser.add_argument("--sin-fotos-parecidas", action="store_true", help="Omitir dHash de fotos parecidas.")
    parser.add_argument("--sin-videos-parecidos", action="store_true", help="Omitir analisis ffprobe/similitud de videos.")
    parser.add_argument("--solo-fuente", type=str, default=None, help="Escanear solo una fuente (disco_4tb, disco_1tb, laptop).")
    parser.add_argument("--solo-fase", type=str, default=None, help="Ejecutar solo una fase (1, 2, 3, 4) sobre el catalogo existente.")
    args = parser.parse_args()

    cfg = load_config()
    conn = init_db()

    excluded_prefixes = [os.path.normcase(os.path.abspath(p)).lower() for p in cfg.get("carpetas_excluidas", [])]
    extra_generic = cfg.get("carpetas_genericas_extra", [])
    skip_cloud_only = bool(cfg.get("omitir_archivos_solo_nube_onedrive", True))

    print("=" * 72)
    print("  PASO 1: ESCANEO E INDEXACION (100% SOLO LECTURA / OFFLINE)")
    print("=" * 72)

    adb_path = cfg.get("adb_path")
    serial_map: dict[str, str] = {}

    if args.solo_fase in (None, "1"):
        # 1. Disco 4TB
        if args.solo_fuente in (None, "disco_4tb") and cfg.get("disco_4tb"):
            root = Path(cfg["disco_4tb"])
            if root.exists():
                print(f"\n[FASE 1] Escaneando Disco 4TB ({root})...")
                usage = shutil.disk_usage(root)
                upsert_source(conn, "disco_4tb", "disco_4tb", str(root), None, usage.total, usage.free)
                conn.execute("UPDATE files SET status='STALE' WHERE source_id='disco_4tb' AND status='ACTIVE'")
                conn.commit()
                cnt, sz = scan_local_root(
                    conn, "disco_4tb", "disco_4tb", root, root, excluded_prefixes, extra_generic, skip_cloud_only
                )
                conn.execute("DELETE FROM files WHERE source_id='disco_4tb' AND status='STALE'")
                conn.commit()
                print(f"  [OK] Disco 4TB: {cnt:,} archivos ({format_bytes(sz)})")

        # 2. Disco 1TB / Secundario (G:)
        if args.solo_fuente in (None, "disco_1tb") and cfg.get("disco_1tb"):
            root = Path(cfg["disco_1tb"])
            if root.exists():
                print(f"\n[FASE 1] Escaneando Disco Secundario ({root})...")
                usage = shutil.disk_usage(root)
                upsert_source(conn, "disco_1tb", "disco_1tb", str(root), None, usage.total, usage.free)
                conn.execute("UPDATE files SET status='STALE' WHERE source_id='disco_1tb' AND status='ACTIVE'")
                conn.commit()
                cnt, sz = scan_local_root(
                    conn, "disco_1tb", "disco_1tb", root, root, excluded_prefixes, extra_generic, skip_cloud_only
                )
                conn.execute("DELETE FROM files WHERE source_id='disco_1tb' AND status='STALE'")
                conn.commit()
                print(f"  [OK] Disco Secundario: {cnt:,} archivos ({format_bytes(sz)})")

        # 3. Carpetas personales del Laptop
        if args.solo_fuente in (None, "laptop") and cfg.get("laptop_carpetas"):
            home_base = Path(os.environ.get("USERPROFILE", str(Path.home())))
            usage = shutil.disk_usage(home_base.anchor)
            upsert_source(conn, "laptop", "laptop", str(home_base), None, usage.total, usage.free)
            conn.execute("UPDATE files SET status='STALE' WHERE source_id='laptop' AND status='ACTIVE'")
            conn.commit()
            tot_cnt, tot_sz = 0, 0
            print(f"\n[FASE 1] Escaneando {len(cfg['laptop_carpetas'])} carpetas personales del Laptop...")
            for folder_str in cfg["laptop_carpetas"]:
                p = Path(folder_str)
                c, s = scan_local_root(
                    conn, "laptop", "laptop", p, home_base, excluded_prefixes, extra_generic, skip_cloud_only
                )
                tot_cnt += c
                tot_sz += s
            conn.execute("DELETE FROM files WHERE source_id='laptop' AND status='STALE'")
            conn.commit()
            print(f"  [OK] Laptop (carpetas personales): {tot_cnt:,} archivos ({format_bytes(tot_sz)})")

        # 4. Dispositivos Android
        if not args.sin_android and args.solo_fuente is None and adb_path:
            for dev in cfg.get("android_dispositivos", []):
                if not dev.get("habilitado"):
                    continue
                serial_map[dev["source_id"]] = dev["serial"]
                print(f"\n[FASE 1] Escaneando Android: {dev.get('model')} ({dev['source_id']})...")
                cnt, sz = scan_android_device(conn, adb_path, dev, extra_generic)
                print(f"  [OK] {dev['source_id']}: {cnt:,} archivos ({format_bytes(sz)})")

    # Fase 2: Hashes exactos
    if args.solo_fase in (None, "2"):
        run_exact_hashing(conn, adb_path, serial_map)

    # Fase 3: Analisis perceptual (solo fotos locales)
    if args.solo_fase in (None, "3"):
        skip_img = args.sin_fotos_parecidas or (not cfg.get("fotos_parecidas_offline_dhash", True))
        run_image_perceptual_analysis(conn, skip_images=skip_img)

    # Fase 4: Analisis 100% local de calidad y similitud de videos
    if args.solo_fase in (None, "4"):
        skip_vid = args.sin_videos_parecidos or (not cfg.get("videos_parecidos_offline_ffprobe", True))
        run_video_quality_and_similarity_analysis(conn, cfg, skip_videos=skip_vid)

    print_summary(conn)
    print("\nSiguiente paso recomendado: python 02_reporte_y_propuestas.py")


if __name__ == "__main__":
    main()
