"""Regression cases for archive consistency. All data lives in temporary directories."""
from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path

from test_polished import _seed_polish_workspace, pol_delta, package_delta

GROUP = "bili_23191782"


class Consistency(unittest.TestCase):
    def test_truncated_link_preview_is_not_a_complete_host(self):
        from export_policy import assert_public
        for fragment in ("https://a...", "http://abc..."):
            assert_public(fragment)
        for url in ("http://abc", "http://abc.", "https://abc.../private", "http://localhost...",
                    "https://api.internal", "http://127.0.0.1", "https://abc...:80"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "Private URL"):
                assert_public(url)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "catalog").mkdir()

    def test_sanitize_multiple_batches_and_sparse_rowids(self):
        import json
        from export_policy import sanitize_database
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE videos(raw_json TEXT)")
            keys = list(range(-12, 100, 2))
            db.executemany("INSERT INTO videos(rowid,raw_json) VALUES (?,?)",
                           [(i, json.dumps({"number": i, "api_token": "private"})) for i in keys])
            sanitize_database(db)
            actual = [json.loads(r[0]) for r in db.execute("SELECT raw_json FROM videos ORDER BY rowid")]
            self.assertEqual(actual, [{"number": i} for i in keys])
            db.execute("INSERT INTO videos VALUES (?)", (json.dumps({"body": "http://localhost"}),))
            with self.assertRaisesRegex(ValueError, "Private URL"):
                sanitize_database(db)

    def test_missing_completed_polish(self):
        _seed_polish_workspace(self.root, [dict(group=GROUP, video_id="BV1", date="2026-01-01",
            title="example", file_name="test.md", markdown="original")])
        p = self.root / "output" / GROUP / "test.md"
        p.unlink()
        with self.assertRaisesRegex(FileNotFoundError, "BV1"):
            pol_delta.detect_polished_delta(self.root, self.root, self.root / "missing")
        p.write_text("changed")
        with self.assertRaisesRegex(ValueError, "BV1"):
            pol_delta.detect_polished_delta(self.root, self.root, self.root / "changed")

    def test_missing_upstream(self):
        for detect in (pol_delta.detect_polished_delta, package_delta.detect_archive_delta,
                       package_delta.detect_asr_delta):
            with self.subTest(detect=detect), self.assertRaises(FileNotFoundError):
                detect(self.root, self.root, self.root / "tmp")

    def test_supplemental_archive(self):
        import archive_schema
        from entity_index import build_baseline_records, write_item_index
        from restore import merge_delta_sqlite_db
        root = self.root
        group = GROUP
        db = root / "state/biliyt.db"
        db.parent.mkdir()
        avatar = root / "downloads/bilibili" / group / "profile/avatar.jpg"
        avatar.parent.mkdir(parents=True)
        avatar.write_bytes(b"first")
        with closing(sqlite3.connect(db)) as con, con:
            for ddl in archive_schema.BILIYT_DDL:
                con.execute(ddl)
            con.execute("INSERT INTO profiles(target_id,platform,name,updated_at) VALUES (?, 'bilibili','a','t')",(group,))
            con.execute("INSERT INTO favorites(target_id,media_id,title,updated_at) VALUES (?, '10','test','t')",(group,))
            con.execute("INSERT INTO profile_snapshots(target_id,fetched_at,likes) VALUES (?, 't',1)",(group,))
        files = {"data/archive/bilibili/" + group + "/profile/avatar.jpg": avatar}
        records = build_baseline_records("archive",db,files,"base")
        self.assertEqual({r["entity_type"] for r in records},{"profile","favorite","profile_snapshot"})
        write_item_index(root / "catalog/items_archive.jsonl",records)
        from unittest.mock import patch
        def detect(key):
            with patch("release_metadata.release_dependency",return_value=dict(base_tag="archive-base-2026.01.01-2026.01.02",parent_tag="archive-base-2026.01.01-2026.01.02",sequence=1)):
                (root / key).mkdir()
                return package_delta.detect_archive_delta(root,root,root/key)
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("UPDATE profiles SET likes=100")
            con.execute("INSERT INTO profile_snapshots(target_id,fetched_at,likes) VALUES (?, 'u',100)",(group,))
        self.assertIsNone(detect("stats"))
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("INSERT INTO favorite_items(target_id,media_id,bvid) VALUES (?, '10','BV1')",(group,))
        avatar.write_bytes(b"second")
        delta = detect("updated")
        self.assertEqual({i["entity_record"]["entity_type"] for i in delta["supplemental"]},
                         {"profile","profile_snapshot","favorite_item"})
        tag = "archive-delta-2026.01.03-2026.01.04"
        out = root / tag
        pkg = package_delta.package_archive_delta(delta,tag=tag,base_tag=delta["dependency"]["base_tag"],
            repo="owner/repo",out_dir=out,max_part_raw_mb=450,compresslevel=1)
        package_delta.smoke_verify_release(out,root)
        import shutil,tarfile
        dest = root / "data/db"
        dest.mkdir(parents=True)
        main = dest / "biliyt.db"
        shutil.copyfile(db,main)
        with closing(sqlite3.connect(main)) as con, con:
            con.execute("DELETE FROM favorite_items")
            con.execute("DELETE FROM profile_snapshots WHERE fetched_at='u'")
        asset = next(a for a in pkg["manifest"]["assets"] if a["kind"]=="sqlite-db")
        with tarfile.open(out/asset["name"]) as tar:
            rel = tar.getnames()[0]
            (root/rel).parent.mkdir(parents=True,exist_ok=True)
            (root/rel).write_bytes(tar.extractfile(rel).read())
        for _ in range(2):
            merge_delta_sqlite_db(rel,root,"archive",pkg["change_records"],db_schema_version=3)
        with closing(sqlite3.connect(main)) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM profile_snapshots").fetchone()[0],2)
            self.assertEqual(con.execute("SELECT bvid FROM favorite_items").fetchall(),[("BV1",)])

        # Absence alone must not remove a favorite. A confirmed event must.
        from release_metadata import delta_items
        write_item_index(root / "catalog/items_archive.jsonl",
                         {r["entity_key"]: r for r in records + [i["entity_record"] for i in delta_items(delta)]})
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("DELETE FROM favorite_items")
        self.assertIsNone(detect("partial"))
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("CREATE TABLE favorite_removals(target_id,media_id,bvid)")
            con.execute("INSERT INTO favorite_removals VALUES (?, '10','BV1')",(group,))
        deletion = detect("removed")
        self.assertEqual([i["operation"] for i in deletion["supplemental"]], ["remove"])
        out2 = root / "removal"
        removed = package_delta.package_archive_delta(deletion,tag=tag,base_tag=delta["dependency"]["base_tag"],
            repo="owner/repo",out_dir=out2,max_part_raw_mb=450,compresslevel=1)
        with tarfile.open(out2/next(a["name"] for a in removed["manifest"]["assets"] if a["kind"]=="sqlite-db")) as tar:
            (root/rel).write_bytes(tar.extractfile(rel).read())
        merge_delta_sqlite_db(rel,root,"archive",removed["change_records"],db_schema_version=3)
        with closing(sqlite3.connect(main)) as con:
            self.assertFalse(con.execute("SELECT * FROM favorite_items").fetchall())

    def test_unchanged_comment_keeps_snapshot_on_thread_change(self):
        import archive_schema
        from restore import merge_delta_sqlite_db
        base = self.root / "data/db/biliyt.db"
        base.parent.mkdir(parents=True)
        delta = self.root / "delta.db"
        for path, count in ((base, 10), (delta, 20)):
            with closing(sqlite3.connect(path)) as con, con:
                for ddl in archive_schema.BILIYT_DDL:
                    con.execute(ddl)
                for idx in range(2 if path==base else 3):
                    body = "edited" if idx==1 and path==delta else "body"
                    con.execute("""INSERT INTO comments(target_id,carrier_kind,oid,rtype,rpid,content,like_count,fetched_at)
                        VALUES (?,'video','10',1,?,?,?,'t')""",(GROUP,str(idx),body,count))
        merge_delta_sqlite_db("delta.db", self.root, "archive")
        with closing(sqlite3.connect(base)) as con:
            self.assertEqual(con.execute("SELECT like_count FROM comments ORDER BY rpid").fetchall(),[(10,),(20,),(20,)])

    def test_semantic_file_changes(self):
        from entity_index import entity_record, change_operation
        def record(likes, title):
            import json
            data = {"title":title,"stats":{"like_count":likes}}
            return entity_record(GROUP,"video","v",data,
                {"data/archive/bilibili/"+GROUP+"/v.info.json":json.dumps(data).encode()})
        old = record(10,"one")
        previous = {old["entity_key"]:old}
        self.assertIsNone(change_operation(record(20,"one"),previous))
        self.assertEqual(change_operation(record(20,"two"),previous),"update")
