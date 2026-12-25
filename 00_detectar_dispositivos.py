# -*- coding: utf-8 -*-
"""
PASO 0: Detectar discos externos (4TB y 1TB), carpetas personales del laptop
y dispositivos Android (celular y tablet) via ADB.
Genera/actualiza config.json sin modificar ningun archivo personal.
"""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import string
from pathlib import Path
from typing import Any

from common import (
    CONFIG_PATH,
    find_adb_executable,
    format_bytes,
    run_adb,
    save_config,
)


def get_windows_drives() -> list[dict[str, Any]]:
    drives: list[dict[str, Any]] = []
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    bitmask = kernel32.GetLogicalDrives()

    for idx, letter in enumerate(string.ascii_uppercase):
        if not (bitmask & (1 << idx)):
            continue
        root = f"{letter}:\\"
        drive_type = kernel32.GetDriveTypeW(root)
        # 2 = Removable, 3 = Fixed (discos internos y externos USB HDD/SSD)
        if drive_type not in (2, 3):
            continue
        try:
            usage = shutil.disk_usage(root)
        except OSError:
            continue

        vol_buf = ctypes.create_unicode_buffer(261)
        fs_buf = ctypes.create_unicode_buffer(261)
        kernel32.GetVolumeInformationW(
            root, vol_buf, 261, None, None, None, fs_buf, 261
        )
        drives.append(
            {
                "letter": letter,
                "root": root,
                "label": vol_buf.value or "(Sin etiqueta)",
                "fs": fs_buf.value or "?",
                "drive_type": "Extraible" if drive_type == 2 else "Disco Local/USB",
                "total_bytes": usage.total,
                "used_bytes": usage.used,
                "free_bytes": usage.free,
            }
        )
    return drives


def detect_laptop_personal_folders() -> list[str]:
    home = Path(os.environ.get("USERPROFILE", str(Path.home())))
    candidates = [
        "Desktop", "Escritorio",
        "Downloads", "Descargas",
        "Documents", "Documentos",
        "Pictures", "Imágenes", "Imagenes",
        "Videos", "Vídeos",
        "Music", "Música", "Musica",
    ]
    found: list[str] = []
    seen_real: set[str] = set()

    bases = [home]
    onedrive = home / "OneDrive"
    if onedrive.is_dir():
        bases.append(onedrive)

    for base in bases:
        for name in candidates:
            p = base / name
            if p.is_dir():
                real = str(p.resolve()).lower()
                if real not in seen_real:
                    seen_real.add(real)
                    found.append(str(p.resolve()))
    return found


def detect_android_devices(adb_path: str | None) -> list[dict[str, Any]]:
    if not adb_path:
        return []
    proc = run_adb(adb_path, ["devices", "-l"], timeout=30)
    if proc.returncode != 0:
        return []

    devices: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial = parts[0]
        state = parts[1]
        model_match = re.search(r"model:(\S+)", line)
        model = model_match.group(1) if model_match else serial

        info: dict[str, Any] = {
            "serial": serial,
            "state": state,
            "model": model,
            "role": "android_celular",
            "sdcard_root": "/sdcard",
            "total_bytes": 0,
            "free_bytes": 0,
        }

        if state == "device":
            # Intentar detectar si es tablet o celular por nombre/propiedades
            low = model.lower()
            if any(k in low for k in ("tab", "pad", "slate")):
                info["role"] = "android_tablet"
            df_proc = run_adb(adb_path, ["shell", "df", "-k", "/sdcard"], serial=serial, timeout=20)
            if df_proc.returncode == 0:
                lines = [ln.strip() for ln in df_proc.stdout.splitlines() if ln.strip()]
                if len(lines) >= 2:
                    cols = lines[-1].split()
                    if len(cols) >= 4 and cols[1].isdigit() and cols[3].isdigit():
                        info["total_bytes"] = int(cols[1]) * 1024
                        info["free_bytes"] = int(cols[3]) * 1024

        devices.append(info)
    return devices


def main() -> None:
    print("=" * 72)
    print("  PASO 0: DETECCION DE DISCOS Y DISPOSITIVOS (100% LOCAL / OFFLINE)")
    print("=" * 72)

    drives = get_windows_drives()
    print("\n[1] Unidades de Windows detectadas:")
    disco_4tb = None
    disco_1tb = None

    for d in drives:
        tb = d["total_bytes"] / (1024**4)
        used_pct = (d["used_bytes"] / d["total_bytes"] * 100) if d["total_bytes"] else 0
        tag = ""
        if d["letter"].upper() == "C":
            tag = " [LAPTOP / SISTEMA]"
        else:
            if tb >= 2.2 and disco_4tb is None:
                disco_4tb = d["root"]
                tag = " -> Asignado como DISCO_4TB (Principal)"
            elif 0.5 <= tb < 2.2 and disco_1tb is None:
                disco_1tb = d["root"]
                tag = " -> Asignado como DISCO_1TB (Secundario)"
        print(
            f"  - {d['root']} ({d['label']}, {d['fs']}) | "
            f"Total: {format_bytes(d['total_bytes'])} | "
            f"Usado: {format_bytes(d['used_bytes'])} ({used_pct:.1f}%) | "
            f"Libre: {format_bytes(d['free_bytes'])}{tag}"
        )

    if not disco_4tb:
        print("\n  [AVISO] No se detecto aun el disco externo de 4 TB.")
    if not disco_1tb:
        print("  [AVISO] No se detecto aun el disco externo de 1 TB.")

    laptop_folders = detect_laptop_personal_folders()
    print("\n[2] Carpetas personales del Laptop detectadas:")
    for f in laptop_folders:
        print(f"  - {f}")

    adb_path = find_adb_executable()
    print(f"\n[3] Android (ADB): {adb_path or 'No encontrado'}")
    android_devices = detect_android_devices(adb_path)
    if not android_devices:
        print("  - No hay dispositivos Android conectados por ADB en este momento.")
        print("    (Conecta celular/tablet por USB y activa 'Depuracion USB' en Opciones de desarrollador).")
    else:
        for dev in android_devices:
            if dev["state"] != "device":
                print(
                    f"  - {dev['serial']} ({dev['model']}): ESTADO = {dev['state']} "
                    "-> Acepta el aviso 'Permitir depuracion USB' en la pantalla del dispositivo."
                )
            else:
                print(
                    f"  - {dev['serial']} ({dev['model']}) [{dev['role']}] | "
                    f"Total: {format_bytes(dev['total_bytes'])} | "
                    f"Libre: {format_bytes(dev['free_bytes'])}"
                )

    cfg: dict[str, Any] = {
        "modo_privacidad_estricto": True,
        "no_imprimir_rutas_videos": True,
        "solo_duplicados_exactos_en_videos": True,
        "fotos_parecidas_offline_dhash": True,
        "dhash_max_distancia": 6,
        "margen_libre_4tb_gb": 50,
        "margen_libre_1tb_gb": 20,
        "adb_path": adb_path,
        "disco_4tb": disco_4tb,
        "disco_1tb": disco_1tb,
        "laptop_carpetas": laptop_folders,
        "android_dispositivos": [
            {
                "source_id": f"{d['role']}_{d['serial']}",
                "source_type": d["role"],
                "serial": d["serial"],
                "model": d["model"],
                "sdcard_root": d["sdcard_root"],
                "estado": d["state"],
                "habilitado": d["state"] == "device",
            }
            for d in android_devices
        ],
        "carpetas_excluidas": [],
        "carpetas_genericas_extra": [],
        "notas": (
            "Puedes editar disco_4tb, disco_1tb, laptop_carpetas o carpetas_excluidas "
            "antes de correr 01_escanear_catalogo.py."
        ),
    }

    save_config(cfg, CONFIG_PATH)
    print(f"\n[OK] Configuracion guardada en: {CONFIG_PATH}")
    print("     Si conectas mas discos o dispositivos Android, vuelve a ejecutar este paso.")


if __name__ == "__main__":
    main()
