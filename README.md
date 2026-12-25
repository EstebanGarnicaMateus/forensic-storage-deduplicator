# Forensic Storage Deduplicator & Multi-Device Organizer (100% Offline)

An offline-first **Python + SQLite (WAL)** data auditing and deduplication pipeline built to consolidate and clean **5 TB+** of fragmented files across laptops, external drives (1 TB / 4 TB), and Android devices (via ADB) with **0% accidental data loss**.

## Key Engineering Highlights
- **Resumable SQLite WAL Catalog:** Indexes multi-device file trees in read-only mode (`01_escanear_catalogo.py`) into a persistent SQLite database (`WAL` mode) supporting safe interruption and resumption.
- **Exact & Perceptual Deduplication:**
  - **Exact binaries & videos:** Byte-size pre-filter + cryptographic `SHA-256` verification (`hashlib`).
  - **Near-duplicate photos:** Local mathematical perceptual hashing (`dHash` via `Pillow`) + `EXIF` & resolution scoring to automatically retain the highest-quality original.
- **Safety-First Architecture (`--dry-run` & Full Rollback):**
  - Simulation mode enabled by default before any file move.
  - Zero automatic deletions: duplicates are quarantined on the same volume (`_REVISAR_DUPLICADOS`) and verified backups are staged in `_LISTO_PARA_BORRAR` only after `SHA-256` confirmation.
  - Every filesystem operation is logged to an append-only `JSONL` transaction log, enabling full 1-command rollback via `99_deshacer_movimientos.py`.
- **100% Offline Privacy:** Zero cloud APIs, zero telemetry, zero external network calls.

## Tech Stack
- **Language:** Python 3.10+
- **Database:** SQLite3 (WAL mode)
- **Libraries:** `Pillow` (dHash + EXIF), `hashlib` (SHA-256), standard library (`pathlib`, `json`, `csv`, `subprocess`)
- **Device Integration:** Android Debug Bridge (`adb`)

## Pipeline Workflow

```powershell
# Copy and edit config.example.json -> config.json
# Step 0: Detect connected drives and Android devices (USB Debugging)
python 00_detectar_dispositivos.py

# Step 1: Read-only scan & SQLite indexing (resumable)
python 01_escanear_catalogo.py

# Step 2: Generate local HTML audit report + consolidation proposals
python 02_reporte_y_propuestas.py

# Step 3: Quarantine duplicates (simulate first, then execute)
python 03_cuarentena_duplicados.py --dry-run
python 03_cuarentena_duplicados.py --ejecutar

# Step 4: Organize & consolidate across drives after reviewing CSV proposals
python 04_organizar_y_consolidar.py --dry-run
python 04_organizar_y_consolidar.py --ejecutar

# Step 5: Stage verified backups for safe cleanup
python 05_liberar_espacio_verificado.py --dry-run
python 05_liberar_espacio_verificado.py --ejecutar

# Emergency Rollback: Revert any executed moves using JSONL audit log
python 99_deshacer_movimientos.py
```

## Author
**Esteban Garnica Mateus** — Physicist | Process Automation Specialist & Data Analyst
[LinkedIn](https://www.linkedin.com/in/esteban-garnica-mateus/) · [GitHub](https://github.com/EstebanGarnicaMateus)
