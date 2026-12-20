# Locked M1-T Test Suite (`tests/core/`)

This test suite defines the **locked TDD contract** for **Milestone M1 (Pure Core & Event Engine)** from `AVGRS-Client-Server-Architecture-Plan.md`.

## Rules for M1-I Implementation
- **Do NOT modify** any file under `tests/core/`.
- **Do NOT alter** public type/enum names, dataclass fields, `CoreErrorCode` values, or function signatures in `src/avgrs/core/`.
- Implement the pure, zero-I/O logic in:
  - `src/avgrs/core/projection.py`
  - `src/avgrs/core/lineage.py`
  - `src/avgrs/core/metrics.py`
  - `src/avgrs/core/external_refs.py`
- Keep `src/avgrs/core/` 100% Python stdlib (zero FastAPI, zero SQLite, zero disk/network I/O, zero wall-clock calls).

## Verification Commands
```bash
.venv/bin/pytest tests/core/
.venv/bin/ruff check src/avgrs/core tests/core
```
