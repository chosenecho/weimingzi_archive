"""Polished entity detection and immutable v2 delta archives."""
from __future__ import annotations
from pathlib import Path
from datetime import datetime, timezone
from archive_common import staged_package, polished_assets, database_assets
from entity_index import build_baseline_records, load_item_index, choose_changes
from export_policy import ALLOWED_GROUPS, export_polished_db, polished_database
from polished_export import prepare_polished


def detect_polished_delta(polish_root: Path, repo_root: Path, tmp_dir: Path, *, parallel=False):
    if not (polish_root / '.data/state.db').is_file():
        raise FileNotFoundError("[polished] UNAVAILABLE: missing .data/state.db")
    previous = load_item_index(repo_root / 'catalog/items_polished.jsonl')
    if any(not record.get('polished_row') for record in previous.values()):
        raise ValueError('Polished index requires complete public rows; use --modules polished --bootstrap-from with a full matching published restore before detecting deltas')
    tmp_dir.mkdir(parents=True, exist_ok=True)
    rows, files, _, metadata = prepare_polished(polish_root, repo_root, list(ALLOWED_GROUPS), tmp_dir,
                                               strict=False, previous=previous, parallel=parallel)
    with polished_database(rows, None, ALLOWED_GROUPS) as db:
        if not files:
            return None
        records = build_baseline_records('polished', db, files, '', changed_only=True)
    items = choose_changes([{'group': r['group'], 'row': r['polished_row'], 'entity_record': r}
                            for r in records], previous)
    from release_metadata import detected_delta
    dates = [str(i['row'].get('upload_date') or datetime.now(timezone.utc).date()) for i in items]
    return detected_delta(repo_root, "polished", dates, items=items, files=files, source_snapshot=metadata)


@staged_package
def package_polished_delta(delta, *, tag, base_tag, repo, out_dir, max_part_raw_mb=450, compresslevel=6):
    entries = {group: set() for group in delta['groups']}
    for item in delta['items']:
        for arc in item['entity_record']['files']:
            entries[item['group']].add((delta['files'][arc], arc))
    assets = list(polished_assets(out_dir, entries, compresslevel, max_part_raw_mb * 1024**2, tag=tag))
    db = out_dir / 'polished-delta.db'
    export_polished_db([i['row'] for i in delta['items']], db, ALLOWED_GROUPS)
    assets.extend(database_assets(out_dir, "polished", db, compresslevel, tag=tag))
    from release_metadata import polished_catalog, polished_groups, write_delta_manifest
    manifest, records = write_delta_manifest("polished", tag, repo, delta, assets, out_dir)
    title = f"[润色 · 增量] {delta['date_start']} ~ {delta['date_end']}"
    with (out_dir / 'RELEASE_NOTES.md').open('w', encoding='utf-8', newline='\n') as handle:
        handle.write(f"## {title}\n\n新增或更新 {len(records)} 条视频润色成稿。\n\npython scripts/restore.py --modules polished --preset full\n")
    grouped = polished_groups((i['row'] for i in delta['items']), delta['groups'])
    catalogs = {group: polished_catalog(rows) for group, rows in grouped}
    return {'module': 'polished', 'tag': tag, 'title': title, 'out_dir': out_dir, 'manifest': manifest,
            'change_records': records, 'csv_rows_by_group': catalogs, 'item_count': len(records),
            'date_start': delta['date_start'], 'date_end': delta['date_end']}
