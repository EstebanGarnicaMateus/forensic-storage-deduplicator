# Forensic Storage Deduplicator & Multi-Device Organizer (Offline)

An offline-first **Python + SQLite (WAL)** data auditing and deduplication pipeline built to inspect and consolidate **over 5 TB** of files across laptops, external drives, and Android devices (via ADB) with dry-run previews and rollback logs so nothing is deleted by mistake.

## Pipeline Architecture

```mermaid
flowchart LR
    S0[00 Detect Devices & ADB] --> S1[01 Read-Only Scan to SQLite WAL]
    S1 --> S2[02 HTML Report & CSV Proposals]
    S2 --> S3[03 Quarantine Duplicates SHA-256 / dHash]
    S3 --> S4[04 Organize & Consolidate]
    S4 --> S5[05 Stage Verified Backups]
    S3 -. JSONL Log .-> R[99 Rollback Moves]
    S4 -. JSONL Log .-> R
    S5 -. JSONL Log .-> R
```

## Key Features
- **Resumable SQLite WAL Catalog:** Indexes multi-device file trees in read-only mode (`01_escanear_catalogo.py`) so long scans can stop and resume safely.
- **Exact & Perceptual Deduplication:**
  - **Exact files & videos:** Byte-size pre-filter followed by `SHA-256` verification (`hashlib`).
  - **Similar photos:** Local perceptual hashing (`dHash` via `Pillow`) plus resolution and `EXIF` scoring to keep the best copy.
- **Safety-First Workflow:**
  - `--dry-run` simulation is available at every mutating step.
  - Zero automatic deletions: duplicates move to `_REVISAR_DUPLICADOS` on the same volume, and verified copies are staged in `_LISTO_PARA_BORRAR` only after `SHA-256` checks.
  - Every move is appended to a `JSONL` transaction log for reversal via `99_deshacer_movimientos.py`.
- **Fully Offline:** No cloud APIs, no telemetry, and no external network requests.

## Tech Stack
- **Language:** Python 3.10+
- **Database:** SQLite3 (WAL mode)
- **Libraries:** `Pillow` (dHash + EXIF), `hashlib` (SHA-256), standard library (`pathlib`, `json`, `csv`, `subprocess`)
- **Device Integration:** Android Debug Bridge (`adb`)

## Quickstart

```powershell
pip install -r requirements.txt
Copy-Item config.example.json config.json

# Step 0: Detect connected drives and Android devices (USB Debugging)
python 00_detectar_dispositivos.py

# Step 1: Read-only scan and SQLite indexing (resumable)
python 01_escanear_catalogo.py

# Step 2: Generate local HTML audit report and CSV proposals
python 02_reporte_y_propuestas.py

# Step 3: Quarantine duplicates (simulate first, then execute)
python 03_cuarentena_duplicados.py --dry-run
python 03_cuarentena_duplicados.py --ejecutar

# Step 4: Organize and consolidate across drives after reviewing proposals
python 04_organizar_y_consolidar.py --dry-run
python 04_organizar_y_consolidar.py --ejecutar

# Step 5: Stage verified backups for manual review
python 05_liberar_espacio_verificado.py --dry-run
python 05_liberar_espacio_verificado.py --ejecutar

# Rollback: Revert executed moves using the JSONL transaction log
python 99_deshacer_movimientos.py
```

## Author
**Esteban Garnica Mateus** — Physicist · Junior Data Analyst & Process Automation  
[Portfolio](https://estebangarnicamateus.github.io/) · [LinkedIn](https://www.linkedin.com/in/esteban-garnica-mateus/) · [GitHub](https://github.com/EstebanGarnicaMateus)
