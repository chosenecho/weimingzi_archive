# AGENTS.md — weimingzi_archive

Lightweight Git index + GitHub Releases archive for creator **未明子** (`bili_23191782`, `yt_wujixuanshi`). Python 3.10+ stdlib only; `gh` CLI is needed only when publishing Releases.

## Core Invariants
1. **Strict creator whitelist**: only `bili_23191782` and `yt_wujixuanshi` may appear in `catalog/`, `manifests/`, SQLite DBs, or Release assets.
2. **Sanitized public exports**: strip local paths (`C:\`, `D:\`, `/opt/`), secrets/cookies, private URLs (`modal.run`, `localhost`), and `sync_runs`. Never package `.mp4`/`.mkv`/`.m4a` binaries or commit `data/` / `release_dist/` / `.tar.gz` / `.db` to Git.
3. **Three-stream release chain**: tags follow `<stream>-<base|delta>-YYYY.MM.DD-YYYY.MM.DD[-rN]` (`asr`, `archive`, `polished`); `catalog/releases.json` pins manifest SHA-256 and base/parent/sequence order. Keep existing v1 releases readable; new releases use manifest v2 + `CHANGES.jsonl`.
4. **GitHub 2 GiB cap**: split large tiers at 450 MB raw by default; ship `MANIFEST.json` + `SHA256SUMS.txt` (+ `CHANGES.jsonl`).
5. **Non-obvious gotchas**:
   - `search_fts` uses SQLite FTS5 `trigram` (queries < 3 chars return 0 hits).
   - Historical dot-truncation collision on `BV19h411Y7bv_p1`/`BV19h411Y7bv_p2` (and 5 other dotted titles) in baseline releases is superseded by `asr-delta-2021.01.22-2024.09.30` and `polished-delta-2021.01.22-2024.09.30`; `restore.py` removes unreferenced superseded files on delta merge.
   - `restore.py` uses HTTP Range resume and extracts with `filter="data"` on Python 3.12+ (plus traversal/symlink checks on older Python).

## Verification
```bash
python -m compileall -q scripts tests
python -m unittest discover -s tests -v
```
