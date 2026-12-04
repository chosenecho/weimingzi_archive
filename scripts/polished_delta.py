"""Polished entity detection and immutable v2 delta archives."""
from __future__ import annotations
import json
from pathlib import Path
from datetime import datetime, timezone
from archive_common import atomic_write_json, build_tar_gz, sha256_file, validate_manifest
from entity_index import build_baseline_records, load_item_index, record_changed, polished_public_row
from export_policy import ALLOWED_GROUPS, export_polished_db, assert_public
from polished_export import prepare_polished


def detect_polished_delta(polish_root: Path, repo_root: Path, tmp_dir: Path):
    if not (polish_root / '.data/state.db').is_file():
        return None
    previous = load_item_index(repo_root / 'catalog/items_polished.jsonl')
    if any(not record.get('polished_row') for record in previous.values()):
        raise ValueError('Polished index requires complete public rows; use --modules polished --bootstrap-from with a full matching published restore before detecting deltas')
    tmp_dir.mkdir(parents=True, exist_ok=True)
    rows, files, _, metadata = prepare_polished(polish_root, repo_root, list(ALLOWED_GROUPS), tmp_dir, strict=False)
    db = tmp_dir / 'polished.db'
    export_polished_db(rows, db, ALLOWED_GROUPS)
    records = build_baseline_records('polished', db, files, '')
    items = []
    for record in records:
        row = record['polished_row']
        old = previous.get(record['entity_key'])
        # Preserve the published v1 digest while also tracking every public SQL
        # field. Legacy indexes must be enriched from a verified full published
        # restore before reaching this comparison.
        row_changed = bool(old and old.get('polished_row') and
                           polished_public_row(row) != polished_public_row(old['polished_row']))
        if record_changed(record, old) or row_changed:
            items.append({'group': row['source_group'], 'row': row, 'entity_record': record,
                          'operation': 'update' if old else 'add'})
    if not items:
        return None
    from release_metadata import release_dependency
    dates = sorted(str(i['row'].get('upload_date') or datetime.now(timezone.utc).date()) for i in items)
    return {'items': items, 'files': files, 'groups': sorted({i['group'] for i in items}),
            'date_start': dates[0], 'date_end': dates[-1], 'source_snapshot': metadata,
            'dependency': release_dependency(repo_root, 'polished')}


def package_polished_delta(delta, *, tag, base_tag, repo, out_dir, max_part_raw_mb=450, compresslevel=6):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    assets = []
    def pack(name, entries, group, kind):
        path = out_dir / name
        count, size = build_tar_gz(path, entries, compresslevel=compresslevel)
        if path.stat().st_size >= 2 * 1024**3:
            raise RuntimeError('Polished delta asset exceeds 2 GiB cap')
        assets.append({'name': name, 'module': 'polished', 'group': group, 'tier': 'light',
                       'kind': kind, 'files': count, 'raw_bytes': size,
                       'archive_bytes': path.stat().st_size, 'sha256': sha256_file(path)})
    for group in delta['groups']:
        paths = sorted({p for item in delta['items'] if item['group'] == group
                        for p in item['entity_record']['files']})
        parts, current, size = [], [], 0
        for relative in paths:
            source = delta['files'][relative]
            if current and max_part_raw_mb > 0 and size + source.stat().st_size > max_part_raw_mb * 1024**2:
                parts.append(current); current, size = [], 0
            current.append((source, relative)); size += source.stat().st_size
        if current:
            parts.append(current)
        for number, entries in enumerate(parts, 1):
            suffix = f'-part{number:02d}' if len(parts) > 1 else ''
            pack(f'{tag}-{group}-md{suffix}.tar.gz', entries, group, 'markdown')
    db = out_dir / 'polished-delta.db'
    export_polished_db([i['row'] for i in delta['items']], db, ALLOWED_GROUPS)
    pack(f'{tag}-polished-db.tar.gz', [(db, f'data/db/deltas/{tag}.db')], '_meta', 'sqlite-db')
    records = []
    for item in delta['items']:
        records.append(dict(item['entity_record'], operation=item['operation'], last_release_tag=tag))
    records.sort(key=lambda r: r['entity_key'])
    assert_public(records, 'polished changes')
    changes = out_dir / 'CHANGES.jsonl'
    with changes.open('w', encoding='utf-8', newline='\n') as handle:
        handle.write(''.join(json.dumps(r, ensure_ascii=False, sort_keys=True) + '\n' for r in records))
    manifest = {'schema_version': 2, 'db_schema_version': 2, 'release_type': 'delta',
                **delta['dependency'], 'date_range': {'start': delta['date_start'], 'end': delta['date_end']},
                'tag': tag, 'repo': repo, 'created_at_utc': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                'modules': ['polished'], 'groups': delta['groups'], 'assets': assets,
                'total_archive_bytes': sum(a['archive_bytes'] for a in assets),
                'total_raw_bytes': sum(a['raw_bytes'] for a in assets), 'source_snapshot': delta['source_snapshot'],
                'changes': {'name': changes.name, 'sha256': sha256_file(changes)}}
    assert_public(manifest, 'manifest'); validate_manifest(manifest)
    mp = out_dir / 'MANIFEST.json'
    atomic_write_json(mp, manifest)
    sums = [f"{a['sha256']}  {a['name']}" for a in assets]
    sums += [f'{sha256_file(changes)}  CHANGES.jsonl', f'{sha256_file(mp)}  MANIFEST.json']
    with (out_dir / 'SHA256SUMS.txt').open('w', encoding='utf-8', newline='\n') as handle:
        handle.write('\n'.join(sums) + '\n')
    title = f"[润色 · 增量] {delta['date_start']} ~ {delta['date_end']}"
    with (out_dir / 'RELEASE_NOTES.md').open('w', encoding='utf-8', newline='\n') as handle:
        handle.write(f"## {title}\n\n新增或更新 {len(records)} 条视频润色成稿。\n\npython scripts/restore.py --modules polished --preset full\n")
    from release_metadata import build_polished_stats_and_catalogs
    catalogs, _ = build_polished_stats_and_catalogs([i['row'] for i in delta['items']], {}, delta['groups'], tag, repo_root=out_dir)
    return {'module': 'polished', 'tag': tag, 'title': title, 'out_dir': out_dir, 'manifest': manifest,
            'change_records': records, 'csv_rows_by_group': catalogs, 'item_count': len(records),
            'date_start': delta['date_start'], 'date_end': delta['date_end']}
