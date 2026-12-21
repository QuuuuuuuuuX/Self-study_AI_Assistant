# Changes from upstream

Baseline: upstream `main` as copied on 2026-10-26 (see ATTRIBUTION.md).

## 2026-10-26
- Repository created as a copy of upstream, with attribution kept in README/ATTRIBUTION.md/LICENSE.
- No functional changes yet.

## 2026-10-26 (local launcher)
- Added `run.sh` (idempotent start: health probe → launch → wait for `/api/health`) and `launch.bat`
  for a Windows desktop shortcut, plus `assets/icon.ico` (7 sizes, 16–256 px).
- Paths in `run.sh` / `launch.bat` are absolute (`/mnt/a/...`, `A:\...`) — adjust if the repo moves.

## 2026-10-26 (bulk import of 7 courses, 89 files)
Two upstream bugs surfaced while importing 89 files at once; both are fixed here.

1. **`database is locked` on parallel ingestion.** Every upload spawned its own
   thread, all writing SQLite with the default 5 s wait. Fix: `busy_timeout=30000`
   plus `timeout=30` on connect (`backend/store.py`), and ingestion now runs through
   a single worker queue instead of one thread per file (`backend/core.py`).
2. **`No module named 'docx'`.** `requirements.txt` never listed `python-docx`, so every
   Word upload failed on a clean install. Added to requirements.

Also added:
- `import_courses.py` — bulk import of `/mnt/a/Robin/XJTLU/<CODE>_<NAME>` folders
  (PDF/DOCX, skips drafts and lock files, de-duplicates by filename).
- `repair_import.py` — re-queues records stuck in `failed` after a partial import.

## 2026-10-26 (generated page notes needed a browser refresh)

Two client/server shape mismatches made freshly generated notes invisible until a full reload.

1. **`POST /api/materials/{mid}/notes/{page}/generate` returned a bare string.** `GET /notes`
   returns `{page, content, edited}` rows, and the reader rendered `n.content` — so a freshly
   generated note rendered as blank and only appeared after a reload re-fetched the list.
   Fix: the endpoint returns the same row shape (`backend/routers/notes.py`), and the reader
   accepts both shapes so an older cached client still works (`frontend/views-tools.js`).
2. **The `已注释 N 页` badge read a cached `notes_count`.** The 4 s poll during batch generation
   only repainted rows, so the number never moved. Fix: the poll writes the fresh count back
   into the cached material before repainting (`frontend/core.js`); single-page generation
   updates the badge as well.

Also bumped asset versions to `?v=20261026a` in `frontend/index.html`: without it a browser
keeps the old `views-tools.js` and the fix appears not to work.

Verified on a 28-page PDF: generated page 3 → response carried `{page: 3, content: …}`,
and `GET /notes` listed page 3 immediately, no reload.

## 2026-11-23 (macOS install)
- Installed on the MacBook Pro: `.venv` with **Python 3.12.16** (via `uv`), all of `requirements.txt`.
- `backend/core.py`: `get_embedder()` now honours a **local model directory**
  (`STUDY_EMBED_MODEL_DIR`, default `data/models/multilingual-minilm/`). When
  `model_optimized.onnx` is present, fastembed gets `specific_model_path` and never
  touches the network or `TMPDIR` (the old default cache lived in the temp dir, which
  the agent runtime wipes). Verified: re-embedding a stored chunk reproduces its DB
  vector with cosine **1.0** (same 384-d space, no re-encoding needed).
- `run.sh`: `APP_DIR` is now derived from the script location instead of the hard-coded
  `/mnt/a/Robin/...` path.
- Added macOS launcher `~/Applications/自主学习.app` (no Desktop shortcut, by request) that runs
  `launcher.py` in the repo venv; server stays on `127.0.0.1:8765`.
- Note on model download: `hf-mirror.com` gives ~100 KB/s per connection and 429s on
  bursts; 8–16 parallel `Range` requests reached ~600 KB/s (235 MB in ~13 min).


## 2026-12-17 (upstream update for AI Industrial AI coursework)
- Updated the installed source from upstream `Terrence20070515/Self-study_AI_Assistant` at `b93ac8f739b181a0b52e5538a98a95e559b39092`.
- Added upstream knowledge maps, wrong-answer review, SQL practice, web-assisted retrieval, and course/grade improvements. Kept SQL practice; removed the assembly-training entry and route because it is outside the current course set.
- Kept Chinese-only AI page notes; retained the local multilingual embedding model path and the macOS launcher configuration.
- Preserved `data/`, `.venv/`, the SQLite learning database, and local model files. Source backup: `/Users/haiyue/Documents/Codex/2026-12-17/github-app/work/self-study-backup/`.
- Installed the added requirements and launched `~/Applications/自主学习.app`; `/api/health` returned `{"ok":true}`.

- 2026-12-17 follow-up: removed the deleted `asm` screen from the frontend view registry; restarted the app and confirmed `/api/health` returns `{"ok":true}`.

- 2026-12-17 follow-up: removed the remaining `syncAsmEntry` call from course opening; the assembly script is no longer loaded in this build.

## 2026-12-21 (notes visible immediately + list/viewer UI tweaks)
- Restored the two note-refresh fixes lost in the 2026-12-17 upstream sync:
  - `POST /api/materials/{mid}/notes/{page}/generate` now returns a row
    `{page, content, edited}` instead of a bare string; the immersive reader also
    accepts the old string shape, so a freshly generated page note renders at once
    (no exit + reopen / refresh needed).
  - The list-page batch poll now writes the fresh `notes_count` back into cached
    materials and repaints course/library lists, so the `已注释 N 页` badge updates live.
- Viewer toolbars (`.imm-top` and `.pv-toolbar`) now put the interactive controls
  first, at the top-left, with the document title after them.
- Material rows no longer show an `打开` button; clicking the file name opens it
  (also keyboard-accessible with Enter/Space).
- Bumped frontend asset cache-bust versions to `20261221a`.
