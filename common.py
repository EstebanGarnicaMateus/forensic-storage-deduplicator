# -*- coding: utf-8 -*-
"""
Utilidades compartidas para el Organizador Local de Almacenamiento.
100% OFFLINE: sin conexiones a internet, sin IA, sin analisis visual de videos.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

# Silenciar cualquier salida de OpenCV/FFmpeg para no imprimir rutas privadas de videos
os.environ.setdefault("OPENCV_LOG_LEVEL", "SILENT")
os.environ.setdefault("OPENCV_FFMPEG_LOGLEVEL", "-8")

BASE_DIR = Path(__file__).resolve().parent
ESTADO_DIR = BASE_DIR / "estado"
REPORTES_DIR = BASE_DIR / "reportes"
CONFIG_PATH = BASE_DIR / "config.json"
DB_PATH = ESTADO_DIR / "catalogo.db"
HISTORIAL_PATH = ESTADO_DIR / "historial_movimientos.jsonl"

ESTADO_DIR.mkdir(parents=True, exist_ok=True)
REPORTES_DIR.mkdir(parents=True, exist_ok=True)

# Extensiones por categoria (en minusculas, con punto)
VIDEO_EXTS = {
    ".mp4", ".mov", ".avi", ".mkv", ".wmv", ".flv", ".webm", ".m4v",
    ".3gp", ".3g2", ".mpg", ".mpeg", ".mts", ".m2ts", ".ts", ".vob",
    ".ogv", ".rm", ".rmvb", ".asf", ".divx", ".f4v",
}

IMAGE_EXTS = {
    ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".gif",
    ".heic", ".heif", ".dng", ".raw", ".cr2", ".nef", ".arw", ".orf",
    ".jfif", ".ico", ".svg",
}

# Solo formatos que Pillow puede abrir de forma segura para dHash (NUNCA videos)
PERCEPTUAL_IMAGE_EXTS = {
    ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".jfif",
    ".heic", ".heif",
}

AUDIO_EXTS = {
    ".mp3", ".wav", ".flac", ".aac", ".ogg", ".opus", ".m4a", ".wma",
    ".aiff", ".alac", ".amr", ".mid", ".midi", ".oga",
}

DOC_EXTS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt",
    ".ods", ".odp", ".txt", ".rtf", ".csv", ".md", ".epub", ".mobi",
    ".pages", ".numbers", ".key", ".xml", ".json",
}

ARCHIVE_EXTS = {
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".iso", ".cab",
}

# Carpetas del sistema o temporales que SIEMPRE se ignoran
SYSTEM_IGNORED_DIRS = {
    "$recycle.bin", "system volume information", "$windows.~bt",
    "$windows.~ws", "windows", "program files", "program files (x86)",
    "programdata", "appdata", "msocache", "recovery", "perflogs",
    "node_modules", ".git", ".svn", "__pycache__", ".venv", "venv",
    ".thumbnails", ".trash", ".trashes", ".spotlight-v100", ".fseventsd",
    "_revisar_duplicados", "_listo_para_borrar", "_organizado",
    "lost.dir", ".android_secure", "android",
}

# Carpetas genericas (Opcion A): los archivos aqui se ordenan por tipo/anio
DEFAULT_GENERIC_FOLDERS = {
    "descargas", "downloads", "download", "escritorio", "desktop",
    "documentos", "documents", "imagenes", "imágenes", "pictures",
    "fotos", "photos", "videos", "vídeos", "movies", "peliculas",
    "musica", "música", "music", "audio", "audios", "sonidos",
    "dcim", "camera", "camara", "cámara", "screenshots", "capturas",
    "capturas de pantalla", "whatsapp", "whatsapp images",
    "whatsapp video", "whatsapp audio", "whatsapp documents",
    "whatsapp voice notes", "whatsapp animated gifs", "sent", "private",
    "telegram", "telegram images", "telegram video", "telegram audio",
    "telegram documents", "bluetooth", "instagram", "facebook",
    "messenger", "snapchat", "tiktok", "snapseed", "recordings",
    "grabaciones", "voice recorder", "almacenamiento", "media", "otros",
    "misc", "varios", "sin clasificar", "new folder", "nueva carpeta",
    "100andro", "100media", "restored", "export", "import",
}

# Palabras de ruido al comparar nombres de carpetas parecidas
FOLDER_NOISE_TOKENS = {
    "cel", "celular", "telefono", "phone", "movil", "tablet", "tab",
    "android", "pc", "laptop", "computador", "computadora", "disco",
    "externo", "copia", "copy", "backup", "respaldo", "respaldos",
    "bak", "nuevo", "nueva", "nuevos", "nuevas", "old", "viejo",
    "vieja", "final", "definitivo", "definitiva", "actualizado",
    "actualizada", "de", "del", "la", "el", "los", "las", "y", "en",
}

# Prioridad de ubicacion cuando hay empate en calidad (mayor numero = preferido)
SOURCE_PRIORITY = {
    "disco_4tb": 50,
    "disco_1tb": 40,
    "laptop": 30,
    "android_celular": 20,
    "android_tablet": 15,
    "otro": 10,
}


def find_adb_executable() -> Optional[str]:
    """Busca adb.exe en PATH y rutas comunes de Android SDK en Windows."""
    import shutil

    in_path = shutil.which("adb")
    if in_path:
        return in_path

    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk" / "platform-tools" / "adb.exe",
        Path(os.environ.get("USERPROFILE", "")) / "AppData" / "Local" / "Android" / "Sdk" / "platform-tools" / "adb.exe",
        Path("C:/Android/Sdk/platform-tools/adb.exe"),
        Path("C:/platform-tools/adb.exe"),
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def classify_extension(ext: str) -> str:
    """Devuelve la categoria principal del archivo segun su extension."""
    e = ext.lower()
    if e in IMAGE_EXTS:
        return "Imagenes"
    if e in VIDEO_EXTS:
        return "Videos"
    if e in AUDIO_EXTS:
        return "Audio"
    if e in DOC_EXTS:
        return "Documentos"
    if e in ARCHIVE_EXTS:
        return "Comprimidos"
    return "Otros"


def is_video_ext(ext: str) -> bool:
    return ext.lower() in VIDEO_EXTS


def format_bytes(num_bytes: int | float | None) -> str:
    if not num_bytes:
        return "0 B"
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(val) < 1024.0:
            return f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{val:.2f} PB"


def strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def normalize_folder_name(name: str) -> str:
    """Normaliza un nombre de carpeta para comparacion (sin tildes, minusculas)."""
    s = strip_accents(name.strip().lower())
    s = re.sub(r"[\s_\-\.]+", " ", s)
    s = re.sub(r"[^a-z0-9 ]+", "", s)
    return s.strip()


def folder_tokens(name: str) -> set[str]:
    """Devuelve tokens significativos de una carpeta, quitando ruido."""
    norm = normalize_folder_name(name)
    tokens = [t for t in norm.split() if t and t not in FOLDER_NOISE_TOKENS]
    return set(tokens) if tokens else set(norm.split())


def is_generic_folder(folder_name: str, extra_generic: Optional[Iterable[str]] = None) -> bool:
    norm = normalize_folder_name(folder_name)
    if not norm:
        return True
    # Carpetas tipo anio puro (2022, 2023) o mes (2023-05) se consideran estructurales genericas
    if re.fullmatch(r"(19|20)\d{2}([\s\-]?\d{2})?", norm):
        return True
    generic_set = set(DEFAULT_GENERIC_FOLDERS)
    if extra_generic:
        generic_set.update(normalize_folder_name(x) for x in extra_generic)
    return norm in generic_set


def detect_thematic_folder(rel_dir: str, extra_generic: Optional[Iterable[str]] = None) -> Optional[str]:
    """
    Dada una ruta relativa de carpeta (ej. 'Documentos/Universidad/Tesis' o 'DCIM/Camera'),
    devuelve el nombre de la carpeta tematica principal (Opcion A), o None si solo
    pertenece a carpetas genericas/raiz.
    """
    if not rel_dir or rel_dir in (".", "/", "\\"):
        return None
    parts = [p for p in re.split(r"[\\/]+", rel_dir) if p and p != "."]
    for part in parts:
        if not is_generic_folder(part, extra_generic):
            return part
    return None


def compute_partial_hash(file_path: Path, file_size: int, chunk_size: int = 65536) -> Optional[str]:
    """
    Calcula hash rapido (inicio + centro + final, 64KB c/u) en modo binario puro.
    Sirve para descartar falsas colisiones de tamanio sin leer gigabytes innecesarios.
    """
    try:
        h = hashlib.blake2b(digest_size=16)
        h.update(str(file_size).encode("ascii"))
        with open(file_path, "rb") as f:
            if file_size <= chunk_size * 3:
                h.update(f.read())
            else:
                h.update(f.read(chunk_size))
                f.seek(file_size // 2)
                h.update(f.read(chunk_size))
                f.seek(max(0, file_size - chunk_size))
                h.update(f.read(chunk_size))
        return h.hexdigest()
    except OSError:
        return None


def compute_full_sha256(file_path: Path, buf_size: int = 1024 * 1024) -> Optional[str]:
    """Calcula SHA-256 completo en modo binario puro (100% offline)."""
    try:
        h = hashlib.sha256()
        with open(file_path, "rb") as f:
            while True:
                chunk = f.read(buf_size)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def analyze_image_offline(file_path: Path) -> dict[str, Any]:
    """
    Analiza UNICAMENTE imagenes (NUNCA videos) 100% offline usando Pillow:
    - dHash 64-bit (para encontrar fotos parecidas / WhatsApp vs original)
    - Resolucion (width x height)
    - Riqueza de metadatos EXIF (fecha original, GPS, camara, etc.)
    - Fecha EXIF original si existe
    """
    result: dict[str, Any] = {
        "width": None,
        "height": None,
        "dhash": None,
        "exif_score": 0,
        "exif_date": None,
    }
    ext = file_path.suffix.lower()
    if ext not in PERCEPTUAL_IMAGE_EXTS:
        return result

    try:
        from PIL import Image, ImageOps
    except ImportError:
        return result

    # Soporte opcional para HEIC/HEIF si pillow-heif esta instalado
    if ext in (".heic", ".heif"):
        try:
            import pillow_heif  # type: ignore
            pillow_heif.register_heif_opener()
        except ImportError:
            return result

    try:
        with Image.open(file_path) as img:
            exif = img.getexif()
            exif_score = 0
            exif_date = None
            if exif:
                # Contar tags presentes + bono por campos valiosos
                exif_score += min(len(exif), 25)
                # 36867: DateTimeOriginal, 306: DateTime, 271: Make, 272: Model, 34853: GPSInfo
                dt_raw = exif.get(36867) or exif.get(306)
                if not dt_raw:
                    try:
                        exif_ifd = exif.get_ifd(0x8769)
                        if exif_ifd:
                            exif_score += min(len(exif_ifd), 25)
                            dt_raw = exif_ifd.get(36867) or exif_ifd.get(36868)
                    except Exception:
                        pass
                if dt_raw and isinstance(dt_raw, str):
                    exif_score += 20
                    m = re.match(r"(\d{4})[:\-](\d{2})[:\-](\d{2})", dt_raw.strip())
                    if m:
                        exif_date = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
                if exif.get(271) or exif.get(272):
                    exif_score += 10
                if exif.get(34853):
                    exif_score += 15

            # Corregir rotacion EXIF antes de calcular dimensiones y dHash
            img_t = ImageOps.exif_transpose(img)
            w, h = img_t.size
            result["width"] = w
            result["height"] = h
            result["exif_score"] = exif_score
            result["exif_date"] = exif_date

            # dHash 64-bit (9x8 escala de grises -> 8x8 diferencias horizontales)
            small = img_t.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
            pixels = list(small.getdata())
            bits = 0
            for row in range(8):
                offset = row * 9
                for col in range(8):
                    bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
            result["dhash"] = f"{bits:016x}"
    except Exception:
        pass

    return result


def configure_utf8_stdio() -> None:
    """Configura stdout/stderr en UTF-8 para evitar errores con emojis en Windows."""
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def is_cloud_only_placeholder(st: os.stat_result) -> bool:
    """
    Detecta archivos 'solo en la nube' de OneDrive (Files On-Demand) en Windows
    para evitar disparar descargas involuntarias al leer o hashear.
    """
    attrs = getattr(st, "st_file_attributes", 0)
    # FILE_ATTRIBUTE_OFFLINE (0x1000) | RECALL_ON_OPEN (0x40000) | RECALL_ON_DATA_ACCESS (0x400000)
    return bool(attrs & (0x00001000 | 0x00040000 | 0x00400000))


def find_ffprobe_executable() -> Optional[str]:
    """Busca ffprobe.exe localmente en PATH."""
    return shutil.which("ffprobe")


def _parse_fps(rate_str: Optional[str]) -> Optional[float]:
    if not rate_str or rate_str in ("0/0", "N/A"):
        return None
    try:
        if "/" in rate_str:
            num, den = rate_str.split("/", 1)
            d = float(den)
            if d > 0:
                val = float(num) / d
                return round(val, 2) if 0 < val < 1000 else None
        val = float(rate_str)
        return round(val, 2) if 0 < val < 1000 else None
    except ValueError:
        return None


def probe_video_metadata_offline(file_path: Path, ffprobe_path: Optional[str]) -> dict[str, Any]:
    """
    Extrae metadatos tecnicos de video (duracion, resolucion, bitrate, codec, fps)
    100% LOCAL leyendo solo cabeceras con ffprobe.
    Nunca decodifica fotogramas, nunca escribe archivos y silencia stderr.
    """
    result: dict[str, Any] = {
        "duration_ms": None,
        "width": None,
        "height": None,
        "bitrate": None,
        "codec": None,
        "fps": None,
    }
    if not ffprobe_path:
        return result

    cmd = [
        ffprobe_path,
        "-v", "quiet",
        "-print_format", "json",
        "-show_entries",
        "format=duration,bit_rate:stream=codec_type,codec_name,width,height,bit_rate,avg_frame_rate,tags:stream_side_data=rotation",
        str(file_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return result
        data = json.loads(proc.stdout.decode("utf-8", errors="replace"))
    except Exception:
        return result

    fmt = data.get("format") or {}
    streams = data.get("streams") or []

    vstream = None
    for s in streams:
        if s.get("codec_type") == "video":
            vstream = s
            break

    dur_raw = fmt.get("duration")
    if dur_raw is not None:
        try:
            dur_f = float(dur_raw)
            if dur_f > 0:
                result["duration_ms"] = int(round(dur_f * 1000))
        except ValueError:
            pass

    br_raw = (vstream.get("bit_rate") if vstream else None) or fmt.get("bit_rate")
    if br_raw is not None:
        try:
            br_i = int(float(br_raw))
            if br_i > 0:
                result["bitrate"] = br_i
        except ValueError:
            pass

    if vstream:
        w = vstream.get("width")
        h = vstream.get("height")
        # Ajustar rotacion 90/270 para tener resolucion de visualizacion consistente
        rot = 0
        tags = vstream.get("tags") or {}
        if "rotate" in tags:
            try:
                rot = int(float(tags["rotate"]))
            except ValueError:
                rot = 0
        else:
            for sd in vstream.get("side_data_list") or []:
                if "rotation" in sd:
                    try:
                        rot = int(float(sd["rotation"]))
                        break
                    except ValueError:
                        pass
        if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
            if abs(rot) % 180 == 90:
                w, h = h, w
            result["width"] = w
            result["height"] = h
        codec = vstream.get("codec_name")
        if codec:
            result["codec"] = str(codec).lower()
        result["fps"] = _parse_fps(vstream.get("avg_frame_rate"))

    return result


def _dhash_gray_array(gray_9x8: Any) -> str:
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (1 if int(gray_9x8[row, col]) > int(gray_9x8[row, col + 1]) else 0)
    return f"{bits:016x}"


def compute_video_fhash_in_memory(file_path: Path, duration_ms: int) -> str:
    """
    Calcula 3 huellas matematicas dHash de 64 bits (al 20%, 50% y 80% del video)
    100% EN MEMORIA RAM usando OpenCV local.
    - CERO conexion a internet / nube.
    - CERO imagenes/fotogramas guardados en disco.
    - CERO rutas impresas en consola.
    Devuelve 'h1,h2,h3' (hex) o 'ERR' si el archivo no se pudo decodificar.
    """
    if not duration_ms or duration_ms <= 0:
        return "ERR"
    try:
        import cv2
        if hasattr(cv2, "setLogLevel"):
            cv2.setLogLevel(0)
    except Exception:
        return "ERR"

    cap = None
    try:
        cap = cv2.VideoCapture(str(file_path))
        if not cap.isOpened():
            return "ERR"
        hashes: list[str] = []
        for frac in (0.20, 0.50, 0.80):
            target_ms = max(0.0, duration_ms * frac)
            cap.set(cv2.CAP_PROP_POS_MSEC, target_ms)
            ok, frame = cap.read()
            if not ok or frame is None:
                # Fallback suave cercano si el seek al 80% falla en algun contenedor
                cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, duration_ms * (frac * 0.85)))
                ok, frame = cap.read()
            if not ok or frame is None:
                return "ERR"
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            small = cv2.resize(gray, (9, 8), interpolation=cv2.INTER_AREA)
            hashes.append(_dhash_gray_array(small))
        return ",".join(hashes) if len(hashes) == 3 else "ERR"
    except Exception:
        return "ERR"
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass


def hamming_distance_hex(h1: str, h2: str) -> int:
    return (int(h1, 16) ^ int(h2, 16)).bit_count()


def video_fhash_distance(fh1: str, fh2: str) -> Optional[tuple[float, int]]:
    """Compara dos huellas video_fhash ('h1,h2,h3'). Devuelve (promedio, maximo) o None."""
    if not fh1 or not fh2 or fh1 == "ERR" or fh2 == "ERR":
        return None
    p1 = fh1.split(",")
    p2 = fh2.split(",")
    if len(p1) != 3 or len(p2) != 3:
        return None
    try:
        dists = [hamming_distance_hex(a, b) for a, b in zip(p1, p2)]
        return (sum(dists) / 3.0, max(dists))
    except ValueError:
        return None


LOSSLESS_IMAGE_EXTS = {".png", ".tif", ".tiff", ".bmp", ".dng", ".raw", ".cr2", ".nef", ".arw", ".orf"}
LOSSLESS_AUDIO_EXTS = {".flac", ".wav", ".alac", ".aiff"}
CODEC_EFFICIENCY = {
    "av1": 1.45,
    "hevc": 1.35,
    "h265": 1.35,
    "vp9": 1.30,
    "h264": 1.00,
    "avc": 1.00,
    "vp8": 0.90,
    "mpeg4": 0.70,
    "wmv3": 0.70,
    "flv1": 0.65,
}


def compute_file_quality_score(row: dict[str, Any]) -> tuple:
    """
    Puntaje para elegir el MEJOR archivo (MAXIMA CALIDAD) dentro de un grupo
    de duplicados exactos o parecidos (fotos, videos, audio, documentos).
    Tupla ordenable de mayor (mejor) a menor (peor):
    1. Calidad visual/tecnica principal:
       - Videos: resolucion * sqrt(bitrate efectivo ajustado por codec)
       - Imagenes: resolucion en pixeles
       - Audio: sin perdida (FLAC/WAV) > bitrate
    2. Bonificacion tecnica secundaria:
       - Videos: resolucion bruta en pixeles
       - Imagenes: formato RAW/sin perdida + riqueza EXIF
    3. Tamanio en bytes (mayor = menos compresion)
    4. No proviene de WhatsApp / Telegram comprimido
    5. Prioridad de dispositivo/disco (4TB > 1TB > laptop > celular > tablet)
    6. Tiene carpeta tematica (no generica)
    7. Fecha de modificacion mas antigua (suele ser el original)
    """
    cat = row.get("category") or ""
    ext = (row.get("ext") or "").lower()
    w = row.get("width") or 0
    h = row.get("height") or 0
    pixels = w * h
    exif_score = row.get("exif_score") or 0
    size_bytes = row.get("size_bytes") or 0
    bitrate = row.get("bitrate") or 0
    codec = (row.get("codec") or "").lower()

    if cat == "Videos":
        mult = CODEC_EFFICIENCY.get(codec, 0.95)
        eff_br = int(bitrate * mult) if bitrate > 0 else 0
        if pixels > 0 and eff_br > 0:
            primary_quality = int(pixels * math.sqrt(eff_br))
        elif pixels > 0:
            primary_quality = pixels * 1000
        else:
            primary_quality = size_bytes
        secondary_quality = pixels
    elif cat == "Imagenes":
        primary_quality = pixels
        lossless_bonus = 1000 if ext in LOSSLESS_IMAGE_EXTS else 0
        secondary_quality = lossless_bonus + exif_score
    elif cat == "Audio":
        primary_quality = 10_000_000 if ext in LOSSLESS_AUDIO_EXTS else bitrate
        secondary_quality = size_bytes
    else:
        primary_quality = size_bytes
        secondary_quality = 0

    path_lower = (row.get("rel_path") or "").lower()
    is_not_whatsapp = 0 if ("whatsapp" in path_lower or "wa0" in path_lower or "telegram" in path_lower) else 1

    src_type = row.get("source_type") or "otro"
    src_prio = SOURCE_PRIORITY.get(src_type, 10)
    has_thematic = 1 if row.get("thematic_folder") else 0

    mtime = row.get("mtime") or 0
    # Preferir el original (mtime mas antiguo si existe, sin ser 0)
    older_bonus = -mtime if mtime > 0 else -9999999999

    return (
        primary_quality,
        secondary_quality,
        size_bytes,
        is_not_whatsapp,
        src_prio,
        has_thematic,
        older_bonus,
    )


def init_db(db_path: Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sources (
            source_id TEXT PRIMARY KEY,
            source_type TEXT NOT NULL,
            root_path TEXT NOT NULL,
            device_serial TEXT,
            total_bytes INTEGER,
            free_bytes INTEGER,
            last_scan TEXT
        );

        CREATE TABLE IF NOT EXISTS files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id TEXT NOT NULL,
            source_type TEXT NOT NULL,
            abs_path TEXT NOT NULL,
            rel_path TEXT NOT NULL,
            rel_dir TEXT NOT NULL,
            file_name TEXT NOT NULL,
            ext TEXT NOT NULL,
            category TEXT NOT NULL,
            thematic_folder TEXT,
            size_bytes INTEGER NOT NULL,
            mtime REAL NOT NULL,
            partial_hash TEXT,
            sha256 TEXT,
            dhash TEXT,
            width INTEGER,
            height INTEGER,
            exif_score INTEGER DEFAULT 0,
            exif_date TEXT,
            duration_ms INTEGER,
            bitrate INTEGER,
            codec TEXT,
            fps REAL,
            video_fhash TEXT,
            status TEXT DEFAULT 'ACTIVE',
            dest_path TEXT,
            verified_sha256 TEXT,
            UNIQUE(source_id, abs_path)
        );

        CREATE INDEX IF NOT EXISTS idx_files_size ON files(size_bytes);
        CREATE INDEX IF NOT EXISTS idx_files_partial ON files(partial_hash);
        CREATE INDEX IF NOT EXISTS idx_files_sha256 ON files(sha256);
        CREATE INDEX IF NOT EXISTS idx_files_category ON files(category);
        CREATE INDEX IF NOT EXISTS idx_files_dhash ON files(dhash);
        CREATE INDEX IF NOT EXISTS idx_files_thematic ON files(thematic_folder);
        CREATE INDEX IF NOT EXISTS idx_files_status ON files(status);
        CREATE INDEX IF NOT EXISTS idx_files_duration ON files(duration_ms);
        """
    )
    # Migracion segura si catalogo.db ya existia sin columnas de video
    existing_cols = {
        r["name"] for r in conn.execute("PRAGMA table_info(files)").fetchall()
    }
    for col, col_type in (
        ("duration_ms", "INTEGER"),
        ("bitrate", "INTEGER"),
        ("codec", "TEXT"),
        ("fps", "REAL"),
        ("video_fhash", "TEXT"),
    ):
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE files ADD COLUMN {col} {col_type}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_files_duration ON files(duration_ms)")
    conn.commit()
    return conn


def load_config(config_path: Path = CONFIG_PATH) -> dict[str, Any]:
    if not config_path.is_file():
        raise FileNotFoundError(
            f"No existe {config_path}. Ejecuta primero: python 00_detectar_dispositivos.py"
        )
    with open(config_path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg: dict[str, Any], config_path: Path = CONFIG_PATH) -> None:
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


def append_history(action: str, src: str, dst: str, extra: Optional[dict[str, Any]] = None) -> None:
    record = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "action": action,
        "src": src,
        "dst": dst,
    }
    if extra:
        record.update(extra)
    with open(HISTORIAL_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def run_adb(adb_path: str, args: list[str], serial: Optional[str] = None, timeout: int = 120) -> subprocess.CompletedProcess:
    cmd = [adb_path]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def safe_unique_dest(dest_path: Path) -> Path:
    """Evita sobrescribir un archivo existente agregando sufijo _1, _2, etc."""
    if not dest_path.exists():
        return dest_path
    stem = dest_path.stem
    suffix = dest_path.suffix
    parent = dest_path.parent
    counter = 1
    while True:
        candidate = parent / f"{stem}_{counter}{suffix}"
        if not candidate.exists():
            return candidate
        counter += 1
