"""Core tests for restore: verification, safe extraction, delta merge, and rollback."""
from __future__ import annotations

import io
import json
import sqlite3
import sys
import tarfile
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import archive_common as common
import restore as restore_mod


def _make_asr_db(path: Path, rows: list[tuple[str, str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as con:
        con.execute("""
            CREATE TABLE media_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_group TEXT NOT NULL,
                video_id TEXT NOT NULL,
                video_path TEXT NOT NULL,
                title TEXT
            )
        """)
        for grp, vid, title in rows:
            con.execute(
                "INSERT INTO media_items (source_group, video_id, video_path, title) VALUES (?, ?, ?, ?)",
                (grp, vid, f"data/transcripts/{grp}/{vid}.txt", title),
            )
        con.commit()


def _make_archive_db(path: Path, videos: list[tuple], comments: list[tuple]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as con:
        con.executescript("""
            CREATE TABLE profiles (target_id TEXT PRIMARY KEY, name TEXT);
            CREATE TABLE profile_snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT, target_id TEXT);
            CREATE TABLE videos (id INTEGER PRIMARY KEY AUTOINCREMENT, target_id TEXT, video_id TEXT, title TEXT);
            CREATE TABLE dynamics (id INTEGER PRIMARY KEY AUTOINCREMENT, target_id TEXT, dynamic_id TEXT, text_content TEXT);
            CREATE TABLE articles (id INTEGER PRIMARY KEY AUTOINCREMENT, target_id TEXT, cv_id TEXT, title TEXT);
            CREATE TABLE comments (id INTEGER PRIMARY KEY AUTOINCREMENT, target_id TEXT, carrier_kind TEXT, oid TEXT, rpid TEXT, content TEXT);
            CREATE TABLE favorites (id INTEGER PRIMARY KEY AUTOINCREMENT, target_id TEXT, media_id TEXT);
            CREATE TABLE favorite_items (id INTEGER PRIMARY KEY AUTOINCREMENT, target_id TEXT, media_id TEXT, bvid TEXT);
            CREATE VIRTUAL TABLE search_fts USING fts5(target_id UNINDEXED, kind UNINDEXED, item_id UNINDEXED, body, tokenize='trigram');
        """)
        for grp, vid, title in videos:
            con.execute("INSERT INTO videos (target_id, video_id, title) VALUES (?, ?, ?)", (grp, vid, title))
            con.execute("INSERT INTO search_fts VALUES (?, 'video', ?, ?)", (grp, vid, title))
        for grp, kind, oid, rpid, body in comments:
            con.execute(
                "INSERT INTO comments (target_id, carrier_kind, oid, rpid, content) VALUES (?, ?, ?, ?, ?)",
                (grp, kind, oid, rpid, body),
            )
            con.execute("INSERT INTO search_fts VALUES (?, 'comment', ?, ?)", (grp, f"{kind}:{oid}:{rpid}", body))
        con.commit()


def _stage_release(
    release_dir: Path,
    *,
    tag: str,
    module: str,
    release_type: str,
    db_file: Path,
    db_arcname: str,
    extra_files: list[tuple[Path, str]] | None = None,
    changes: list[dict] | None = None,
    base_tag: str | None = None,
    parent_tag: str | None = None,
    sequence: int | None = None,
) -> dict:
    release_dir.mkdir(parents=True, exist_ok=True)
    assets = []
    db_arc = release_dir / f"{tag}-db.tar.gz"
    cnt, raw = common.build_tar_gz(db_arc, [(db_file, db_arcname)])
    assets.append({
        "name": db_arc.name, "module": module, "group": "_meta",
        "tier": "light", "kind": "sqlite-db", "files": cnt,
        "raw_bytes": raw, "archive_bytes": db_arc.stat().st_size,
        "sha256": common.sha256_file(db_arc),
    })
    if extra_files:
        txt_arc = release_dir / f"{tag}-bili-light.tar.gz"
        cnt, raw = common.build_tar_gz(txt_arc, extra_files)
        assets.append({
            "name": txt_arc.name, "module": module, "group": "bili_23191782",
            "tier": "light", "kind": "text+srt" if module == "asr" else "markdown",
            "files": cnt, "raw_bytes": raw, "archive_bytes": txt_arc.stat().st_size,
            "sha256": common.sha256_file(txt_arc),
        })
    changes_path = release_dir / "CHANGES.jsonl"
    changes_path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in (changes or [])),
        encoding="utf-8",
    )
    manifest = {
        "schema_version": 2,
        "db_schema_version": 1,
        "release_type": release_type,
        "tag": tag,
        "modules": [module],
        "groups": ["bili_23191782"],
        "assets": assets,
        "total_archive_bytes": sum(a["archive_bytes"] for a in assets),
        "total_raw_bytes": sum(a["raw_bytes"] for a in assets),
        "changes": {"name": "CHANGES.jsonl", "sha256": common.sha256_file(changes_path)},
    }
    if release_type == "delta":
        manifest.update(base_tag=base_tag, parent_tag=parent_tag, sequence=sequence)
    mpath = release_dir / "MANIFEST.json"
    mpath.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    sums = [f"{a['sha256']}  {a['name']}" for a in assets]
    sums += [f"{common.sha256_file(changes_path)}  CHANGES.jsonl", f"{common.sha256_file(mpath)}  MANIFEST.json"]
    (release_dir / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
    return manifest


class RestoreTests(unittest.TestCase):
    def test_safe_extract_rejects_traversal_and_symlinks(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            evil_traversal = root / "traversal.tar.gz"
            with tarfile.open(evil_traversal, "w:gz") as tf:
                info = tarfile.TarInfo("../outside.txt")
                info.size = 2
                tf.addfile(info, fileobj=io.BytesIO(b"hi"))
            with self.assertRaises(RuntimeError):
                restore_mod.safe_extract_tar_gz(evil_traversal, root / "dest")

            evil_sym = root / "sym.tar.gz"
            with tarfile.open(evil_sym, "w:gz") as tf:
                info = tarfile.TarInfo("data/link")
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tf.addfile(info)
            with self.assertRaises(RuntimeError):
                restore_mod.safe_extract_tar_gz(evil_sym, root / "dest")

    def test_base_and_delta_restore_roundtrip_and_sha_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dest = root / "dest"
            base_db = root / "src_base.db"
            delta_db = root / "src_delta.db"
            _make_asr_db(base_db, [("bili_23191782", "BV1a", "原始标题")])
            _make_asr_db(delta_db, [
                ("bili_23191782", "BV1a", "修订标题"),
                ("bili_23191782", "BV1b", "新增视频"),
            ])
            txt = root / "BV1a.txt"
            txt.write_text("测试转录正文", encoding="utf-8")

            base_dir = root / "rel_base"
            delta_dir = root / "rel_delta"
            base_tag = "asr-base-2026.01.01-2026.01.02"
            delta_tag = "asr-delta-2026.01.03-2026.01.04"
            _stage_release(
                base_dir, tag=base_tag, module="asr", release_type="base",
                db_file=base_db, db_arcname="data/db/asr_pipeline.db",
                extra_files=[(txt, "data/transcripts/bili_23191782/BV1a.txt")],
            )
            _stage_release(
                delta_dir, tag=delta_tag, module="asr", release_type="delta",
                db_file=delta_db, db_arcname=f"data/db/deltas/{delta_tag}.db",
                base_tag=base_tag, parent_tag=base_tag, sequence=1,
            )

            # Offline delta without base is saved_only
            solo = restore_mod.restore_single_release(
                repo="o/r", tag=delta_tag, work_dir=delta_dir, dest_dir=root / "solo",
                preset="light", groups=None, modules=None, tiers=None,
                online=False, skip_verify=False, list_only=False,
            )
            self.assertEqual(solo.status, "saved_only")

            # List-only does not extract
            listed = restore_mod.restore_single_release(
                repo="o/r", tag=base_tag, work_dir=base_dir, dest_dir=dest,
                preset="light", groups=None, modules=None, tiers=None,
                online=False, skip_verify=False, list_only=True,
            )
            self.assertEqual(listed.status, "listed")
            self.assertFalse((dest / "data").exists())

            # Base + delta apply and merge
            res_base = restore_mod.restore_single_release(
                repo="o/r", tag=base_tag, work_dir=base_dir, dest_dir=dest,
                preset="full", groups=None, modules=None, tiers=None,
                online=False, skip_verify=False, list_only=False,
            )
            self.assertEqual(res_base.status, "applied")
            res_delta = restore_mod.restore_single_release(
                repo="o/r", tag=delta_tag, work_dir=delta_dir, dest_dir=dest,
                preset="full", groups=None, modules=None, tiers=None,
                online=False, skip_verify=False, list_only=False,
            )
            self.assertEqual(res_delta.status, "applied")

            with closing(sqlite3.connect(dest / "data/db/asr_pipeline.db")) as con:
                rows = dict(con.execute("SELECT video_id, title FROM media_items").fetchall())
            self.assertEqual(rows, {"BV1a": "修订标题", "BV1b": "新增视频"})

            # Tampered archive triggers SHA-256 mismatch
            (base_dir / f"{base_tag}-db.tar.gz").write_bytes(b"corrupted")
            with self.assertRaises(RuntimeError):
                restore_mod.restore_single_release(
                    repo="o/r", tag=base_tag, work_dir=base_dir, dest_dir=root / "bad",
                    preset="light", groups=None, modules=None, tiers=None,
                    online=False, skip_verify=False, list_only=False,
                )

    def test_archive_delta_replaces_empty_comment_carrier_and_fts_and_rolls_back_on_schema_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dest = root / "dest"
            base_db = dest / "data/db/biliyt.db"
            delta_db = dest / "data/db/deltas/archive-delta-2026.01.03-2026.01.04.db"
            _make_archive_db(
                base_db,
                videos=[("bili_23191782", "BV1x", "黑格尔旧标题")],
                comments=[("bili_23191782", "video", "BV1x", "1001", "旧评论黑格尔")],
            )
            # Delta updates video title and empties comments for carrier video:BV1x
            _make_archive_db(
                delta_db,
                videos=[("bili_23191782", "BV1x", "黑格尔新标题")],
                comments=[],
            )
            changes = [{"entity_key": "bili_23191782:comments:video:BV1x", "entity_type": "comments"}]
            restore_mod.merge_delta_sqlite_db(
                "data/db/deltas/archive-delta-2026.01.03-2026.01.04.db",
                dest, "archive", changes=changes,
            )
            with closing(sqlite3.connect(base_db)) as con:
                self.assertEqual(con.execute("SELECT title FROM videos WHERE video_id='BV1x'").fetchone()[0], "黑格尔新标题")
                self.assertEqual(con.execute("SELECT COUNT(*) FROM comments").fetchone()[0], 0)
                fts_hits = con.execute("SELECT kind, body FROM search_fts WHERE search_fts MATCH '黑格尔'").fetchall()
                self.assertEqual(fts_hits, [("video", "黑格尔新标题")])

            # Incompatible schema rolls back cleanly without corrupting base_db
            bad_delta = dest / "data/db/deltas/bad.db"
            _make_archive_db(bad_delta, videos=[("bili_23191782", "BV1x", "不应写入")], comments=[])
            with closing(sqlite3.connect(bad_delta)) as con:
                con.execute("ALTER TABLE videos ADD COLUMN extra_col TEXT")
                con.commit()
            with self.assertRaises(ValueError):
                restore_mod.merge_delta_sqlite_db("data/db/deltas/bad.db", dest, "archive")
            with closing(sqlite3.connect(base_db)) as con:
                self.assertEqual(con.execute("SELECT title FROM videos WHERE video_id='BV1x'").fetchone()[0], "黑格尔新标题")

    def test_delta_merge_removes_superseded_truncated_files(self):
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td)
            base_db = dest / "data/db/asr_pipeline.db"
            delta_db = dest / "data/db/deltas/asr-delta-2026.12.02.db"
            base_db.parent.mkdir(parents=True, exist_ok=True)
            delta_db.parent.mkdir(parents=True, exist_ok=True)
            schema = """
                CREATE TABLE media_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_group TEXT NOT NULL,
                    video_id TEXT NOT NULL,
                    video_path TEXT NOT NULL,
                    txt_path TEXT,
                    srt_path TEXT,
                    json_path TEXT
                )
            """
            old_txt = "data/transcripts/bili_23191782/2021-05-24 - 致分哲小将2.txt"
            new_p1 = "data/transcripts/bili_23191782/2021-05-24 - 致分哲小将2.0 [BV19h411Y7bv_p1].txt"
            new_p2 = "data/transcripts/bili_23191782/2021-05-24 - 致分哲小将2.0 [BV19h411Y7bv_p2].txt"
            for rel, body in [(old_txt, "old"), (new_p1, "p1"), (new_p2, "p2")]:
                fp = dest / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(body, encoding="utf-8")
            with closing(sqlite3.connect(base_db)) as con:
                con.execute(schema)
                con.executemany(
                    "INSERT INTO media_items (source_group, video_id, video_path, txt_path) VALUES (?,?,?,?)",
                    [
                        ("bili_23191782", "BV19h411Y7bv_p1", "videos/p1.mp4", old_txt),
                        ("bili_23191782", "BV19h411Y7bv_p2", "videos/p2.mp4", old_txt),
                    ],
                )
                con.commit()
            with closing(sqlite3.connect(delta_db)) as con:
                con.execute(schema)
                con.executemany(
                    "INSERT INTO media_items (source_group, video_id, video_path, txt_path) VALUES (?,?,?,?)",
                    [
                        ("bili_23191782", "BV19h411Y7bv_p1", "videos/p1.mp4", new_p1),
                        ("bili_23191782", "BV19h411Y7bv_p2", "videos/p2.mp4", new_p2),
                    ],
                )
                con.commit()
            restore_mod.merge_delta_sqlite_db("data/db/deltas/asr-delta-2026.12.02.db", dest, "asr")
            self.assertFalse((dest / old_txt).exists())
            self.assertTrue((dest / new_p1).is_file())
            self.assertTrue((dest / new_p2).is_file())


if __name__ == "__main__":
    unittest.main()
