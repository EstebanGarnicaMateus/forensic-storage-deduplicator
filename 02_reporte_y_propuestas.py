# -*- coding: utf-8 -*-
"""
PASO 2: Analisis 100% SOLO LECTURA y generacion de reportes y propuestas locales.
Genera en reportes/:
  1. resumen_duplicados.html        -> Panel local offline (sin previews de video)
  2. propuesta_fusiones_carpetas.csv -> Carpetas con nombres parecidos para que apruebes (SI/NO)
  3. plan_laptop.csv                 -> Carpetas de tu laptop para elegir que archivar y que dejar
Y guarda estado/plan_duplicados.json para el Paso 3.

PRIVACIDAD: Nunca imprime nombres ni rutas de archivos/videos en la terminal.
"""

from __future__ import annotations

import csv
import difflib
import html
import json
import os
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any

from common import (
    ESTADO_DIR,
    REPORTES_DIR,
    compute_file_quality_score,
    configure_utf8_stdio,
    folder_tokens,
    format_bytes,
    hamming_distance_hex,
    init_db,
    load_config,
    normalize_folder_name,
    video_fhash_distance,
)

PLAN_DUP_PATH = ESTADO_DIR / "plan_duplicados.json"
HTML_REPORT_PATH = REPORTES_DIR / "resumen_duplicados.html"
FUSIONES_CSV_PATH = REPORTES_DIR / "propuesta_fusiones_carpetas.csv"
LAPTOP_CSV_PATH = REPORTES_DIR / "plan_laptop.csv"


class UnionFind:
    def __init__(self, items: list[Any]) -> None:
        self.parent = {x: x for x in items}

    def find(self, x: Any) -> Any:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: Any, b: Any) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def build_exact_duplicate_groups(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], set[int]]:
    rows = conn.execute(
        """
        SELECT *
        FROM files
        WHERE status='ACTIVE'
          AND sha256 IS NOT NULL
          AND sha256 IN (
              SELECT sha256 FROM files
              WHERE status='ACTIVE' AND sha256 IS NOT NULL
              GROUP BY sha256 HAVING COUNT(*) >= 2
          )
        ORDER BY size_bytes DESC, sha256
        """
    ).fetchall()

    by_hash: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_hash[r["sha256"]].append(dict(r))

    groups: list[dict[str, Any]] = []
    discarded_ids: set[int] = set()

    for sha, items in by_hash.items():
        items_sorted = sorted(items, key=compute_file_quality_score, reverse=True)
        keep = items_sorted[0]
        discards = items_sorted[1:]
        for d in discards:
            discarded_ids.add(d["id"])
        groups.append(
            {
                "tipo_duplicado": "EXACTO",
                "categoria": keep["category"],
                "sha256": sha,
                "size_bytes": keep["size_bytes"],
                "recuperable_bytes": sum(d["size_bytes"] for d in discards),
                "conservar": keep,
                "descartar": discards,
            }
        )

    groups.sort(key=lambda g: g["recuperable_bytes"], reverse=True)
    return groups, discarded_ids


def build_similar_photo_groups(
    conn: sqlite3.Connection,
    already_discarded_ids: set[int],
    max_dist: int = 6,
) -> list[dict[str, Any]]:
    """
    Encuentra fotos visualmente parecidas usando dHash 64-bit (100% offline, SOLO IMAGENES).
    Usa indexacion por 8 bloques de 8 bits (principio del palomar: si distancia <= 6,
    al menos 2 de los 8 bloques coinciden exactamente -> busqueda rapidisima sin O(N^2)).
    """
    rows = conn.execute(
        """
        SELECT *
        FROM files
        WHERE status='ACTIVE'
          AND category='Imagenes'
          AND dhash IS NOT NULL
          AND dhash != 'ERR'
          AND length(dhash) = 16
        """
    ).fetchall()

    photos = [dict(r) for r in rows if r["id"] not in already_discarded_ids]
    if len(photos) < 2:
        return []

    # Indice por 8 bloques de 8 bits (2 caracteres hex por bloque)
    buckets: list[dict[str, list[int]]] = [defaultdict(list) for _ in range(8)]
    for idx, p in enumerate(photos):
        dh = p["dhash"]
        for b in range(8):
            buckets[b][dh[b * 2 : (b + 1) * 2]].append(idx)

    uf = UnionFind(list(range(len(photos))))
    checked_pairs: set[tuple[int, int]] = set()

    for idx, p in enumerate(photos):
        dh = p["dhash"]
        w1, h1 = p.get("width") or 0, p.get("height") or 0
        ratio1 = (w1 / h1) if (w1 and h1) else 0.0

        candidates: set[int] = set()
        for b in range(8):
            chunk = dh[b * 2 : (b + 1) * 2]
            lst = buckets[b][chunk]
            # Evitar buckets patologicos (ej. fotos totalmente negras/blancas)
            if len(lst) <= 400:
                candidates.update(lst)

        for cand in candidates:
            if cand <= idx:
                continue
            pair = (idx, cand)
            if pair in checked_pairs:
                continue
            checked_pairs.add(pair)

            q = photos[cand]
            dist = hamming_distance_hex(dh, q["dhash"])
            if dist <= max_dist:
                # Validar relacion de aspecto similar (evita falsos positivos)
                w2, h2 = q.get("width") or 0, q.get("height") or 0
                ratio2 = (w2 / h2) if (w2 and h2) else 0.0
                if ratio1 > 0 and ratio2 > 0:
                    diff_ratio = abs(ratio1 - ratio2) / max(ratio1, ratio2)
                    if diff_ratio > 0.15:
                        continue
                uf.union(idx, cand)

    clusters: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for idx, p in enumerate(photos):
        clusters[uf.find(idx)].append(p)

    groups: list[dict[str, Any]] = []
    for members in clusters.values():
        if len(members) < 2:
            continue
        # Evitar agrupar si todos ya tienen mismo sha256 (ya cubiertos)
        items_sorted = sorted(members, key=compute_file_quality_score, reverse=True)
        keep = items_sorted[0]
        discards = items_sorted[1:]
        groups.append(
            {
                "tipo_duplicado": "FOTO_PARECIDA",
                "categoria": "Imagenes",
                "sha256": None,
                "size_bytes": keep["size_bytes"],
                "recuperable_bytes": sum(d["size_bytes"] for d in discards),
                "conservar": keep,
                "descartar": discards,
            }
        )

    groups.sort(key=lambda g: g["recuperable_bytes"], reverse=True)
    return groups


def build_similar_video_groups(
    conn: sqlite3.Connection,
    already_discarded_ids: set[int],
    max_diff_ms: int = 1200,
    max_diff_pct: float = 0.015,
    max_avg_dist: float = 9.0,
    max_single_dist: int = 12,
) -> list[dict[str, Any]]:
    """
    Encuentra videos repetidos en DISTINTA CALIDAD (ej. 1080p original vs 480p WhatsApp)
    100% offline usando duracion + proporcion + huella matematica 3-frame (video_fhash).
    Siempre conserva el video con MAXIMA calidad (resolucion + bitrate efectivo + codec).
    """
    rows = conn.execute(
        """
        SELECT *
        FROM files
        WHERE status='ACTIVE'
          AND category='Videos'
          AND duration_ms >= 2000
          AND video_fhash IS NOT NULL
          AND video_fhash != 'ERR'
        ORDER BY duration_ms ASC
        """
    ).fetchall()

    vids = [dict(r) for r in rows if r["id"] not in already_discarded_ids]
    if len(vids) < 2:
        return []

    uf = UnionFind(list(range(len(vids))))
    n = len(vids)

    for i in range(n):
        v1 = vids[i]
        d1 = v1["duration_ms"]
        w1, h1 = v1.get("width") or 0, v1.get("height") or 0
        r1 = (w1 / h1) if (w1 and h1) else 0.0
        fh1 = v1["video_fhash"]
        tol = max(max_diff_ms, int(d1 * max_diff_pct))

        j = i + 1
        while j < n and (vids[j]["duration_ms"] - d1) <= tol:
            v2 = vids[j]
            # Si tienen mismo sha256 ya fueron agrupados como exactos
            if v1.get("sha256") and v1.get("sha256") == v2.get("sha256"):
                j += 1
                continue
            w2, h2 = v2.get("width") or 0, v2.get("height") or 0
            r2 = (w2 / h2) if (w2 and h2) else 0.0
            if r1 > 0 and r2 > 0:
                if abs(r1 - r2) / max(r1, r2) > 0.20:
                    j += 1
                    continue
            dist_res = video_fhash_distance(fh1, v2["video_fhash"])
            if dist_res is not None:
                avg_d, max_d = dist_res
                if avg_d <= max_avg_dist and max_d <= max_single_dist:
                    uf.union(i, j)
            j += 1

    clusters: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for idx, v in enumerate(vids):
        clusters[uf.find(idx)].append(v)

    groups: list[dict[str, Any]] = []
    for members in clusters.values():
        if len(members) < 2:
            continue
        items_sorted = sorted(members, key=compute_file_quality_score, reverse=True)
        keep = items_sorted[0]
        discards = items_sorted[1:]
        groups.append(
            {
                "tipo_duplicado": "VIDEO_PARECIDO",
                "categoria": "Videos",
                "sha256": None,
                "size_bytes": keep["size_bytes"],
                "recuperable_bytes": sum(d["size_bytes"] for d in discards),
                "conservar": keep,
                "descartar": discards,
            }
        )

    groups.sort(key=lambda g: g["recuperable_bytes"], reverse=True)
    return groups


def build_folder_merge_proposals(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """
    Detecta carpetas tematicas con nombres iguales o parecidos entre todos los
    almacenamientos para proponer su fusion (requiere aprobacion del usuario).
    """
    rows = conn.execute(
        """
        SELECT thematic_folder, source_id, COUNT(*) AS cnt, SUM(size_bytes) AS total_b
        FROM files
        WHERE status='ACTIVE' AND thematic_folder IS NOT NULL AND thematic_folder != ''
        GROUP BY thematic_folder, source_id
        """
    ).fetchall()

    folder_stats: dict[str, dict[str, Any]] = {}
    for r in rows:
        name = r["thematic_folder"]
        st = folder_stats.setdefault(
            name, {"name": name, "count": 0, "bytes": 0, "sources": set()}
        )
        st["count"] += r["cnt"]
        st["bytes"] += r["total_b"] or 0
        st["sources"].add(r["source_id"])

    names = sorted(folder_stats.keys())
    if not names:
        return []

    uf = UnionFind(names)
    norm_cache = {n: normalize_folder_name(n) for n in names}
    tok_cache = {n: folder_tokens(n) for n in names}

    for i in range(len(names)):
        n1 = names[i]
        s1, t1 = norm_cache[n1], tok_cache[n1]
        if len(s1) < 3:
            continue
        for j in range(i + 1, len(names)):
            n2 = names[j]
            s2, t2 = norm_cache[n2], tok_cache[n2]
            if len(s2) < 3:
                continue

            similar = False
            if s1 == s2:
                similar = True
            elif t1 and t2 and t1 == t2:
                # Ej: "Fotos 2023" y "fotos_2023_cel" y "2023 Fotos"
                similar = True
            else:
                ratio = difflib.SequenceMatcher(None, s1, s2).ratio()
                if ratio >= 0.80:
                    similar = True
                elif t1 and t2:
                    inter = len(t1 & t2)
                    union = len(t1 | t2)
                    if union > 0 and (inter / union) >= 0.67 and inter >= 2:
                        similar = True

            if similar:
                uf.union(n1, n2)

    clusters: dict[str, list[str]] = defaultdict(list)
    for n in names:
        clusters[uf.find(n)].append(n)

    proposals: list[dict[str, Any]] = []
    group_idx = 1
    for members in clusters.values():
        # Proponer fusion si hay >=2 variantes de nombre O si la misma carpeta existe en >=2 fuentes
        all_sources: set[str] = set()
        total_cnt = 0
        total_b = 0
        for m in members:
            all_sources.update(folder_stats[m]["sources"])
            total_cnt += folder_stats[m]["count"]
            total_b += folder_stats[m]["bytes"]

        if len(members) >= 2 or len(all_sources) >= 2:
            # Elegir nombre canonico: el mas poblado (desempate por nombre mas limpio/corto)
            best_name = sorted(
                members,
                key=lambda m: (folder_stats[m]["count"], -len(m)),
                reverse=True,
            )[0]
            tipo = "NOMBRES_PARECIDOS" if len(members) >= 2 else "MISMA_CARPETA_EN_VARIOS_DISCOS"
            proposals.append(
                {
                    "GRUPO_ID": f"FUSION_{group_idx:03d}",
                    "TIPO": tipo,
                    "CARPETA_DESTINO_PROPUESTA": best_name,
                    "CARPETAS_ORIGEN": " | ".join(sorted(members)),
                    "DISPOSITIVOS": ", ".join(sorted(all_sources)),
                    "TOTAL_ARCHIVOS": total_cnt,
                    "TAMANIO_TOTAL": format_bytes(total_b),
                    "APROBAR": "REVISAR",
                }
            )
            group_idx += 1

    proposals.sort(key=lambda p: p["TOTAL_ARCHIVOS"], reverse=True)
    return proposals


def build_laptop_plan(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """
    Lista las carpetas de primer y segundo nivel del laptop para que el usuario
    elija cuales archivar a los discos externos y cuales mantener en el laptop.
    """
    rows = conn.execute(
        """
        SELECT rel_dir, COUNT(*) AS cnt, SUM(size_bytes) AS total_b
        FROM files
        WHERE status='ACTIVE' AND source_id='laptop'
        GROUP BY rel_dir
        """
    ).fetchall()

    grouped: dict[str, dict[str, Any]] = {}
    for r in rows:
        rel_dir = r["rel_dir"] or "(Raiz)"
        parts = [p for p in rel_dir.replace("\\", "/").split("/") if p and p != "."]
        # Agrupar hasta 2 niveles (ej. "Documents/Universidad", "Downloads/(sueltos)")
        if len(parts) >= 2:
            key = f"{parts[0]}/{parts[1]}"
        elif len(parts) == 1:
            key = f"{parts[0]}/(archivos_sueltos)"
        else:
            key = "(raiz)"
        st = grouped.setdefault(key, {"CARPETA_LAPTOP": key, "ARCHIVOS": 0, "BYTES": 0})
        st["ARCHIVOS"] += r["cnt"]
        st["BYTES"] += r["total_b"] or 0

    plan = []
    for st in sorted(grouped.values(), key=lambda x: x["BYTES"], reverse=True):
        plan.append(
            {
                "CARPETA_LAPTOP": st["CARPETA_LAPTOP"],
                "ARCHIVOS": st["ARCHIVOS"],
                "TAMANIO": format_bytes(st["BYTES"]),
                "ACCION": "MANTENER_EN_LAPTOP",
                "OPCIONES_VALIDAS": "MANTENER_EN_LAPTOP | ARCHIVAR_A_DISCO | COPIAR_Y_MANTENER",
            }
        )
    return plan


def _fmt_duration(ms: int | None) -> str:
    if not ms or ms <= 0:
        return ""
    sec = int(round(ms / 1000.0))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def write_html_report(
    exact_groups: list[dict[str, Any]],
    similar_video_groups: list[dict[str, Any]],
    similar_photo_groups: list[dict[str, Any]],
    per_drive_savings: dict[str, int],
) -> None:
    """Genera reporte HTML 100% local y offline (sin previews ni miniaturas de video)."""
    def fmt_item(it: dict[str, Any]) -> str:
        meta = f"{format_bytes(it['size_bytes'])}"
        if it.get("width") and it.get("height"):
            meta += f" | {it['width']}x{it['height']}"
        if it.get("bitrate"):
            meta += f" | {it['bitrate']/1_000_000:.2f} Mbps"
        if it.get("codec"):
            meta += f" | {it['codec']}"
        if it.get("duration_ms") and it["duration_ms"] > 0:
            meta += f" | {_fmt_duration(it['duration_ms'])}"
        if it.get("exif_score"):
            meta += f" | EXIF:{it['exif_score']}"
        if it.get("exif_date"):
            meta += f" | Fecha:{it['exif_date']}"
        return (
            f"<b>[{html.escape(it['source_id'])}]</b> "
            f"<code>{html.escape(it['abs_path'])}</code> "
            f"<span class='meta'>({html.escape(meta)})</span>"
        )

    rows_html = []
    all_groups = exact_groups[:300] + similar_video_groups[:300] + similar_photo_groups[:300]
    for idx, g in enumerate(all_groups, 1):
        tipo = g["tipo_duplicado"]
        badge_cls = "exact" if tipo == "EXACTO" else ("vid" if tipo == "VIDEO_PARECIDO" else "similar")
        discards_li = "".join(f"<li>{fmt_item(d)}</li>" for d in g["descartar"])
        rows_html.append(
            f"""
            <tr data-tipo="{html.escape(tipo)}">
              <td>{idx}</td>
              <td><span class="badge {badge_cls}">{html.escape(tipo)}</span><br>{html.escape(g['categoria'])}</td>
              <td>{format_bytes(g['recuperable_bytes'])}</td>
              <td class="keep">{fmt_item(g['conservar'])}</td>
              <td class="discard"><ul>{discards_li}</ul></td>
            </tr>
            """
        )

    drive_cards = "".join(
        f"<div class='card'><h3>{html.escape(src)}</h3><p>{format_bytes(b)} recuperables</p></div>"
        for src, b in sorted(per_drive_savings.items(), key=lambda x: x[1], reverse=True)
    )

    doc = f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <title>Reporte Local de Duplicados y Calidad Maxima (100% Offline)</title>
  <style>
    body {{ font-family: Segoe UI, Arial, sans-serif; margin: 24px; background: #0f172a; color: #e2e8f0; }}
    h1, h2 {{ color: #38bdf8; }}
    .cards {{ display: flex; flex-wrap: wrap; gap: 12px; margin: 16px 0 24px; }}
    .card {{ background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 14px 18px; min-width: 190px; }}
    .card h3 {{ margin: 0 0 6px; font-size: 14px; color: #94a3b8; }}
    .card p {{ margin: 0; font-size: 20px; font-weight: bold; color: #4ade80; }}
    .filters {{ display: flex; gap: 8px; margin-bottom: 14px; flex-wrap: wrap; }}
    .filters button {{ background: #1e293b; color: #e2e8f0; border: 1px solid #475569; padding: 7px 14px; border-radius: 6px; cursor: pointer; font-weight: 600; }}
    .filters button.active {{ background: #0284c7; border-color: #38bdf8; color: #fff; }}
    table {{ width: 100%; border-collapse: collapse; background: #1e293b; font-size: 13px; }}
    th, td {{ border: 1px solid #334155; padding: 8px 10px; text-align: left; vertical-align: top; }}
    th {{ background: #0b1220; position: sticky; top: 0; }}
    code {{ color: #f8fafc; word-break: break-all; }}
    .meta {{ color: #94a3b8; font-size: 12px; }}
    .badge {{ display: inline-block; padding: 2px 7px; border-radius: 4px; font-weight: bold; font-size: 11px; }}
    .exact {{ background: #1d4ed8; color: #fff; }}
    .vid {{ background: #d97706; color: #fff; }}
    .similar {{ background: #7c3aed; color: #fff; }}
    .keep {{ background: rgba(22, 163, 74, 0.12); }}
    .discard {{ background: rgba(220, 38, 38, 0.10); }}
    ul {{ margin: 0; padding-left: 16px; }}
    .note {{ background: #1e293b; border-left: 4px solid #38bdf8; padding: 12px 16px; margin-bottom: 18px; }}
  </style>
</head>
<body>
  <h1>Reporte Local de Duplicados y Maxima Calidad</h1>
  <div class="note">
    <b>Privacidad 100% local:</b> Generado completamente offline en tu PC, sin subir archivos a internet ni a la nube,
    y sin miniaturas ni previews de video. Mostrando hasta los 300 grupos mas grandes de cada tipo
    (el plan completo esta en <code>estado/plan_duplicados.json</code>).
  </div>
  <h2>Espacio recuperable estimado por almacenamiento</h2>
  <div class="cards">{drive_cards or '<p>Sin duplicados detectados.</p>'}</div>
  <h2>Detalle de grupos ({len(exact_groups):,} exactos | {len(similar_video_groups):,} videos baja calidad | {len(similar_photo_groups):,} fotos parecidas)</h2>
  <div class="filters">
    <button class="active" onclick="filterTipo('ALL', this)">Todos</button>
    <button onclick="filterTipo('EXACTO', this)">Exactos ({len(exact_groups):,})</button>
    <button onclick="filterTipo('VIDEO_PARECIDO', this)">Videos distinta calidad ({len(similar_video_groups):,})</button>
    <button onclick="filterTipo('FOTO_PARECIDA', this)">Fotos parecidas ({len(similar_photo_groups):,})</button>
  </div>
  <table>
    <thead>
      <tr>
        <th>#</th>
        <th>Tipo</th>
        <th>Ahorro</th>
        <th>CONSERVAR (Maxima calidad)</th>
        <th>MOVER A _REVISAR_DUPLICADOS</th>
      </tr>
    </thead>
    <tbody>
      {''.join(rows_html)}
    </tbody>
  </table>
  <script>
    function filterTipo(tipo, btn) {{
      document.querySelectorAll('.filters button').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      document.querySelectorAll('tbody tr').forEach(tr => {{
        tr.style.display = (tipo === 'ALL' || tr.dataset.tipo === tipo) ? '' : 'none';
      }});
    }}
  </script>
</body>
</html>
"""
    with open(HTML_REPORT_PATH, "w", encoding="utf-8") as f:
        f.write(doc)


def main() -> None:
    configure_utf8_stdio()
    cfg = load_config()
    conn = init_db()

    print("=" * 72)
    print("  PASO 2: ANALISIS Y GENERACION DE PROPUESTAS (100% SOLO LECTURA)")
    print("=" * 72)

    exact_groups, discarded_exact_ids = build_exact_duplicate_groups(conn)
    max_dist = int(cfg.get("dhash_max_distancia", 6))
    similar_photo_groups = build_similar_photo_groups(conn, discarded_exact_ids, max_dist=max_dist)

    similar_video_groups: list[dict[str, Any]] = []
    if cfg.get("videos_parecidos_offline_ffprobe", True):
        similar_video_groups = build_similar_video_groups(
            conn,
            discarded_exact_ids,
            max_diff_ms=int(cfg.get("video_max_duracion_diff_ms", 1200)),
            max_diff_pct=float(cfg.get("video_max_duracion_diff_pct", 0.015)),
            max_avg_dist=float(cfg.get("video_dhash_max_avg_dist", 9)),
            max_single_dist=int(cfg.get("video_dhash_max_single_dist", 12)),
        )

    all_groups = exact_groups + similar_video_groups + similar_photo_groups

    per_drive_savings: dict[str, int] = defaultdict(int)
    per_cat_savings: dict[str, int] = defaultdict(int)
    for g in all_groups:
        for d in g["descartar"]:
            per_drive_savings[d["source_id"]] += d["size_bytes"]
            per_cat_savings[d["category"]] += d["size_bytes"]

    # Guardar plan completo para el Paso 3
    with open(PLAN_DUP_PATH, "w", encoding="utf-8") as f:
        json.dump(
            {
                "exact_groups_count": len(exact_groups),
                "similar_video_groups_count": len(similar_video_groups),
                "similar_photo_groups_count": len(similar_photo_groups),
                "groups": all_groups,
            },
            f,
            indent=2,
            ensure_ascii=False,
        )

    # Generar HTML local
    write_html_report(exact_groups, similar_video_groups, similar_photo_groups, per_drive_savings)

    # Generar CSV de propuestas de fusion de carpetas
    proposals = build_folder_merge_proposals(conn)
    with open(FUSIONES_CSV_PATH, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "GRUPO_ID", "TIPO", "CARPETA_DESTINO_PROPUESTA",
                "CARPETAS_ORIGEN", "DISPOSITIVOS", "TOTAL_ARCHIVOS",
                "TAMANIO_TOTAL", "APROBAR",
            ],
        )
        writer.writeheader()
        writer.writerows(proposals)

    # Generar CSV de plan del laptop
    laptop_plan = build_laptop_plan(conn)
    with open(LAPTOP_CSV_PATH, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["CARPETA_LAPTOP", "ARCHIVOS", "TAMANIO", "ACCION", "OPCIONES_VALIDAS"],
        )
        writer.writeheader()
        writer.writerows(laptop_plan)

    # Resumen numerico seguro en consola (CERO rutas ni nombres de videos)
    exact_bytes = sum(g["recuperable_bytes"] for g in exact_groups)
    sim_vid_bytes = sum(g["recuperable_bytes"] for g in similar_video_groups)
    sim_photo_bytes = sum(g["recuperable_bytes"] for g in similar_photo_groups)
    total_indexed = conn.execute("SELECT COALESCE(SUM(size_bytes),0) FROM files WHERE status='ACTIVE'").fetchone()[0]
    net_unique = max(0, total_indexed - exact_bytes - sim_vid_bytes - sim_photo_bytes)

    print(f"\n[1] Duplicados EXACTOS (todos los tipos, SHA-256 binario):")
    print(f"    - Grupos: {len(exact_groups):,} | Espacio recuperable: {format_bytes(exact_bytes)}")

    print(f"\n[2] Videos repetidos en MENOR CALIDAD (100% local ffprobe + huella RAM):")
    print(f"    - Grupos: {len(similar_video_groups):,} | Espacio recuperable: {format_bytes(sim_vid_bytes)}")

    print(f"\n[3] Fotos PARECIDAS en menor calidad (100% offline dHash + EXIF):")
    print(f"    - Grupos: {len(similar_photo_groups):,} | Espacio recuperable: {format_bytes(sim_photo_bytes)}")

    print("\n[4] Espacio recuperable por almacenamiento:")
    for src, b in sorted(per_drive_savings.items(), key=lambda x: x[1], reverse=True):
        print(f"    - {src:<28}: {format_bytes(b)}")

    print("\n[5] Espacio recuperable por categoria:")
    for cat, b in sorted(per_cat_savings.items(), key=lambda x: x[1], reverse=True):
        print(f"    - {cat:<28}: {format_bytes(b)}")

    print("\n[6] Calculo de capacidad (D: + G: vs datos unicos):")
    src_caps = conn.execute(
        "SELECT source_id, total_bytes, free_bytes FROM sources WHERE source_id IN ('disco_4tb', 'disco_1tb')"
    ).fetchall()
    ext_total = sum((r["total_bytes"] or 0) for r in src_caps)
    print(f"    - Total actual indexado (con duplicados): {format_bytes(total_indexed)}")
    print(f"    - Total unico estimado (sin duplicados):  {format_bytes(net_unique)}")
    if ext_total > 0:
        margin = (cfg.get("margen_libre_4tb_gb", 50) + cfg.get("margen_libre_1tb_gb", 20)) * (1024**3)
        usable_ext = max(0, ext_total - margin)
        print(f"    - Capacidad util D: + G: (con margen):    {format_bytes(usable_ext)}")
        if net_unique <= usable_ext:
            print("    -> [VIABLE] Despues de deduplicar, todo cabe holgadamente en D: + G:!")
        else:
            diff = net_unique - usable_ext
            print(f"    -> [ATENCION] Aun faltarian aprox. {format_bytes(diff)} (recuerda que F: tiene 366 GB libres).")

    print(f"\n[7] Propuestas generadas para tu revision manual:")
    print(f"    - Reporte visual local:   {HTML_REPORT_PATH}")
    print(f"    - Fusiones de carpetas:   {FUSIONES_CSV_PATH} ({len(proposals)} propuestas)")
    print(f"    - Plan del laptop:        {LAPTOP_CSV_PATH} ({len(laptop_plan)} carpetas)")
    print("\nPROXIMOS PASOS:")
    print("  1) Abre reportes/resumen_duplicados.html en tu navegador (local, sin internet).")
    print("  2) Ejecuta primero: python 03_cuarentena_duplicados.py --dry-run")
    print("  3) Revisa y aprueba (cambia REVISAR -> SI o NO) en reportes/propuesta_fusiones_carpetas.csv")
    print("     y elige que archivar en reportes/plan_laptop.csv antes del Paso 4.")


if __name__ == "__main__":
    main()
