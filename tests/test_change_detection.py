"""Content-aware delta integration tests; every database/file is temporary."""
import csv
from contextlib import contextmanager
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import package_delta as delta
from export_policy import ASR_COLUMNS

GROUP = "bili_23191782"


@contextmanager
def database(path):
    connection = sqlite3.connect(path)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


class ChangeDetectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        (self.repo / "catalog").mkdir(parents=True)
        source_repo = Path(__file__).resolve().parents[1]
        for name in ("stats.json", "releases.json"):
            shutil.copy2(source_repo / "catalog" / name, self.repo / "catalog" / name)
        for source in (source_repo / "catalog").glob("*.csv"):
            with source.open(encoding="utf-8", newline="") as handle:
                fields = next(csv.reader(handle))
            with (self.repo / "catalog" / source.name).open("w", encoding="utf-8", newline="") as handle:
                csv.writer(handle).writerow(fields)
        self.asr = self.root / "asr"
        self.transcripts = self.asr / "data/transcripts" / GROUP
        self.transcripts.mkdir(parents=True)
        self.asr_db = self.asr / "data/pipeline.db"
        with database(self.asr_db) as conn:
            conn.execute("CREATE TABLE media_items (" + ",".join(f'"{key}" {value}' for key, value in ASR_COLUMNS.items()) + ")")
            conn.execute("CREATE TABLE pipeline_runs (id INTEGER PRIMARY KEY)")
            for index in (1, 2):
                conn.execute("INSERT INTO media_items(id,source_group,video_id,title,video_rel_path,duration_sec,txt_path,srt_path,json_path,asr_status,asr_finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                             (index, GROUP, f"BVshared_p{index}", "Shared content", "2020-01-01 - Shared.mp4", 120, "shared.txt", "shared.srt", "shared.json", "done", "2026-01-01"))
        (self.transcripts / "shared.txt").write_text("original transcript", encoding="utf-8")
        (self.transcripts / "shared.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\noriginal transcript\n", encoding="utf-8")
        self.archive = self.root / "archive"
        self.downloads = self.archive / "downloads/bilibili" / GROUP
        self.downloads.mkdir(parents=True)
        (self.archive / "state").mkdir()
        self.archive_db = self.archive / "state/biliyt.db"
        with database(self.archive_db) as conn:
            for ddl in delta.BILIYT_DDL:
                conn.execute(ddl)
            conn.execute("INSERT INTO videos(target_id,platform,video_id,aid,title,upload_date,archived_at,updated_at) VALUES(?,?,?,?,?,?,?,?)", (GROUP,"bilibili","BVold","10","Old title","2020-01-01","2026-01-01","2026-01-01"))
            self.add_comment(conn, "1", "first comment")
        self.info = self.downloads / "2020-01-01 - Old [BVold].info.json"
        self.info.write_text(json.dumps({"title":"Old title", "fetched_at":"first", "view_count":10}), encoding="utf-8")
        (self.downloads / "2020-01-01 - Old [BVold].comments.json").write_text('[{"rpid":"1","content":"first comment"}]', encoding="utf-8")

    def add_comment(self, conn, rpid, content):
        conn.execute("INSERT INTO comments(target_id,carrier_kind,oid,rtype,rpid,content,fetched_at,published_at) VALUES(?,?,?,?,?,?,?,?)", (GROUP,"video","10",1,rpid,content,"2026-01-01","2020-01-01"))

    def detect(self, stream):
        snap = Path(tempfile.mkdtemp(dir=self.root))
        fn, source = (delta.detect_asr_delta,self.asr) if stream == "asr" else (delta.detect_archive_delta,self.archive)
        return fn(source,self.repo,snap)

    def remember(self, stream, result):
        entries = result.get("items",[]) + result.get("videos",[]) + result.get("dynamics",[]) + result.get("articles",[]) + result.get("comments",[])
        delta.write_item_index(self.repo / "catalog" / f"items_{stream}.jsonl", [item["entity_record"] for item in entries])

    def test_existing_asr_retranscription_updates_both_shared_entities(self):
        first = self.detect("asr")
        self.remember("asr", first)
        self.assertIsNone(self.detect("asr"))
        (self.transcripts / "shared.txt").write_text("corrected transcript", encoding="utf-8")
        changed = self.detect("asr")
        self.assertEqual(len(changed["items"]),2)
        self.assertTrue(all(item["operation"] == "update" for item in changed["items"]))
        self.assertEqual(changed["items"][0]["entity_record"]["files"], changed["items"][1]["entity_record"]["files"])

    def test_optional_json_backfill_and_timestamp_noise(self):
        first = self.detect("asr")
        self.remember("asr", first)
        with database(self.asr_db) as conn:
            conn.execute("UPDATE media_items SET asr_finished_at='2026-12-01',asr_started_at='2026-12-01',asr_updated_at='2026-12-01',asr_attempts=9,asr_progress=100,audio_finished_at='2026-12-01',video_mtime=123456789")
        self.assertIsNone(self.detect("asr"))
        (self.transcripts / "shared.json").write_text('{"segments":[{"text":"original transcript"}]}',encoding="utf-8")
        changed = self.detect("asr")
        self.assertEqual(len(changed["items"]),2)
        self.assertIsNotNone(changed["items"][0]["json_file"])

    def test_archive_old_id_content_and_subtitle_backfill(self):
        self.remember("archive",self.detect("archive"))
        self.assertIsNone(self.detect("archive"))
        subtitle = self.downloads / "2020-01-01 - Old [BVold].srt"
        subtitle.write_text("new platform subtitle",encoding="utf-8")
        changed = self.detect("archive")
        self.assertEqual(len(changed["videos"]),1)
        self.assertEqual(changed["videos"][0]["operation"],"update")
        self.remember("archive",changed)
        with database(self.archive_db) as conn:
            conn.execute("UPDATE videos SET title='Corrected title'")
        self.assertEqual(self.detect("archive")["videos"][0]["operation"],"update")

    def test_only_fetch_timestamps_and_engagement_change_is_noop(self):
        self.remember("archive",self.detect("archive"))
        with database(self.archive_db) as conn:
            conn.execute("UPDATE videos SET updated_at='later',view_count=999")
            conn.execute("UPDATE comments SET fetched_at='later',like_count=42")
        self.info.write_text(json.dumps({"title":"Old title","fetched_at":"later","view_count":999}),encoding="utf-8")
        self.assertIsNone(self.detect("archive"))

    def test_new_comment_without_new_carrier_and_empty_replacement(self):
        self.remember("archive",self.detect("archive"))
        with database(self.archive_db) as conn:
            self.add_comment(conn,"2","second comment")
        changed = self.detect("archive")
        self.assertEqual(changed["videos"],[])
        self.assertEqual(len(changed["comments"]),1)
        record = changed["comments"][0]["entity_record"]
        self.assertEqual(record["entity_key"],GROUP+":comments:video:10")
        self.assertEqual(record["comment_stats"]["comments"],2)
        self.remember("archive",changed)
        with database(self.archive_db) as conn:
            conn.execute("DELETE FROM comments")
        changed = self.detect("archive")
        self.assertEqual(changed["comments"][0]["entity_record"]["comment_stats"]["comments"],0)

    def test_partial_upstream_preserves_unseen_historical_comments_and_stats(self):
        # Publish an initial state containing both a historical video and a current video with comments.
        self.remember("archive", self.detect("archive"))
        index_path = self.repo / "catalog" / "items_archive.jsonl"
        records = delta.load_item_index(index_path)
        hist_comment_key = GROUP + ":comments:video:999"
        records[hist_comment_key] = {
            "entity_key": hist_comment_key,
            "entity_type": "comments",
            "group": GROUP,
            "item_id": "video:999",
            "carrier_kind": "video",
            "oid": "999",
            "content_sha256": "a" * 64,
            "files": {f"data/archive/bilibili/{GROUP}/comments/video-999.comments.json": "b" * 64},
            "file_sizes": {f"data/archive/bilibili/{GROUP}/comments/video-999.comments.json": 128},
            "comment_stats": {"comments": 50, "carriers": 1, "pinned": 1, "up_comments": 2, "date_max": "2024-01-01"},
            "fingerprint_version": 1,
            "last_release_tag": "archive-base-2020.01.01-2020.01.01",
        }
        delta.write_item_index(index_path, records.values())

        # Partial upstream (missing video 999) with no changes to current video must be a no-op.
        self.assertIsNone(self.detect("archive"))

        # Adding a comment on the current video must not clear unseen historical carrier 999.
        with database(self.archive_db) as conn:
            self.add_comment(conn, "2", "second comment")
        changed = self.detect("archive")
        self.assertEqual([c["oid"] for c in changed["comments"]], ["10"])
        merged = delta.load_item_index(index_path)
        for item in changed["comments"]:
            rec = dict(item["entity_record"])
            merged[rec["entity_key"]] = rec
        delta.write_item_index(index_path, merged.values())

        # Recomputing stats from the updated index must retain all historical + current comments.
        import release_metadata as rm
        stats = {
            "modules": {
                "asr": {"groups": {}},
                "archive": {
                    "groups": {
                        GROUP: {"videos": {"comments": {}}, "dynamics": {"comments": {}}, "articles": {"comments": {}}}
                    }
                },
            }
        }
        rm.recompute_index_stats(self.repo, stats)
        self.assertEqual(stats["modules"]["archive"]["total_comments"], 52)
        self.assertEqual(stats["modules"]["archive"]["groups"][GROUP]["videos"]["comments"]["carriers"], 2)

    def package(self, stream, result, tag):
        fn = delta.package_asr_delta if stream == "asr" else delta.package_archive_delta
        return fn(result,tag=tag,base_tag=result["dependency"]["base_tag"],repo="example/archive",out_dir=self.root/tag,max_part_raw_mb=1,compresslevel=1)

    def test_v2_manifest_changes_and_shared_file_dedup(self):
        result = self.detect("asr")
        package = self.package("asr",result,"asr-delta-2020.01.01-2020.01.01")
        manifest = package["manifest"]
        self.assertEqual(manifest["schema_version"],2)
        self.assertEqual(manifest["parent_tag"],result["dependency"]["parent_tag"])
        self.assertEqual(manifest["sequence"],result["dependency"]["sequence"])
        changes = package["out_dir"] / "CHANGES.jsonl"
        self.assertEqual(manifest["changes"]["sha256"],delta.sha256_file(changes))
        self.assertEqual(len(changes.read_text(encoding="utf-8").splitlines()),2)
        self.assertIn("CHANGES.jsonl",(package["out_dir"] / "SHA256SUMS.txt").read_text())
        text_assets = [a for a in manifest["assets"] if a["kind"] == "text+srt"]
        self.assertEqual(sum(a["files"] for a in text_assets),2)

    def test_repeat_metadata_does_not_accumulate_stats(self):
        package = self.package("archive",self.detect("archive"),"archive-delta-2020.01.01-2020.01.01")
        delta.update_repo_metadata(self.repo,None,package)
        before = (self.repo / "catalog/stats.json").read_bytes()
        delta.update_repo_metadata(self.repo,None,package)
        self.assertEqual(before,(self.repo / "catalog/stats.json").read_bytes())
        stats=json.loads(before)
        self.assertEqual(stats["modules"]["archive"]["groups"][GROUP]["videos"]["comments"]["comments"],1)

    def test_index_initialization_distinguishes_empty_published_stream(self):
        path=self.repo / "catalog/items_asr.jsonl"
        self.assertFalse(delta.item_index_initialized(path))
        delta.write_item_index(path,[])
        self.assertTrue(delta.item_index_initialized(path))
        self.assertEqual(delta.load_item_index(path),{})

    def test_baseline_then_unchanged_upstream_is_noop(self):
        import package_archive
        output = self.root / "archive-base-test"
        package_archive.package_archive("archive-base-2020.01.01-2020.01.01", self.archive,
                                        self.root / "missing-history", output, [GROUP], compresslevel=1)
        shutil.copy2(output / "metadata/catalog/items_archive.jsonl", self.repo / "catalog/items_archive.jsonl")
        self.assertIsNone(self.detect("archive"))

    def test_comment_files_are_rendered_from_current_database(self):
        self.remember("archive",self.detect("archive"))
        with database(self.archive_db) as conn:
            self.add_comment(conn,"2","second comment")
        changed = self.detect("archive")
        item = changed["comments"][0]
        files = [path for path in item["files"] if path.suffix == ".json"]
        self.assertTrue(files)
        rows = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual({row["rpid"] for row in rows},{"1","2"})
        package = self.package("archive",changed,"archive-delta-2020.01.01-2020.01.01")
        import tarfile
        db_asset = next(asset for asset in package["manifest"]["assets"] if asset["kind"] == "sqlite-db")
        extracted = self.root / "extracted-comments"
        with tarfile.open(package["out_dir"] / db_asset["name"]) as archive:
            if sys.version_info >= (3, 12):
                archive.extractall(extracted, filter="data")
            else:
                archive.extractall(extracted)  # Locally generated trusted fixture.
        db_path = next(extracted.rglob("*.db"))
        with database(db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0],2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM search_fts WHERE body MATCH 'second'").fetchone()[0],1)

    def published_restore(self):
        restored = self.root / "published"
        (restored / "data/db").mkdir(parents=True)
        shutil.copy2(self.asr_db,restored / "data/db/asr_pipeline.db")
        shutil.copytree(self.asr / "data/transcripts",restored / "data/transcripts")
        index=json.loads((self.repo / "catalog/releases.json").read_text())
        state={"schema_version":2,"releases":{}}
        for sequence, release in enumerate([index["streams"]["asr"]["base"]]+index["streams"]["asr"]["deltas"]):
            state["releases"][release["tag"]]={"manifest_sha256":release["manifest_sha256"],"scopes":[{"preset":"full","groups":list(delta.ALLOWED_GROUPS),"tiers":["light","full","db","raw","images"]}],"files":[],
                "assets":{}, "asset_members":{}, "db_schema_version":1, "sequence":sequence,
                "parent_tag": release.get("parent_tag"), "base_tag":release.get("base_tag")}
        (restored / ".weimingzi-restore.json").write_text(json.dumps(state),encoding="utf-8")
        return restored,state

    def test_bootstrap_uses_published_bytes_and_rejects_partial_restore(self):
        restored,state=self.published_restore()
        words=restored / "data/transcripts" / GROUP / "shared.json"
        words.write_text('{"segments": [], "fetched_at": "published-time"}',encoding="utf-8")
        delta.bootstrap_indexes(restored,self.repo,{"asr"})
        records=delta.load_item_index(self.repo / "catalog/items_asr.jsonl")
        self.assertEqual(len(records),2)
        self.assertEqual(next(iter(records.values()))["files"][f"data/transcripts/{GROUP}/shared.json"],delta.sha256_file(words))
        state["releases"][next(iter(state["releases"]))]["scopes"][0]["preset"]="light"
        (restored / ".weimingzi-restore.json").write_text(json.dumps(state),encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"full preset"):
            delta.bootstrap_indexes(restored,self.repo,{"asr"})

    def test_bootstrap_rejects_unindexed_successor(self):
        restored,state=self.published_restore()
        state["releases"]["asr-delta-unindexed"]={}
        (restored / ".weimingzi-restore.json").write_text(json.dumps(state),encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"outside the current indexed chain"):
            delta.bootstrap_indexes(restored,self.repo,{"asr"})

    def test_publish_recovers_before_pull_and_detection(self):
        order=[]
        delta.write_item_index(self.repo / "catalog/items_asr.jsonl",[])
        with patch.object(sys,"argv",["package_delta.py","--module","asr","--publish","--repo-root",str(self.repo)]), patch("publish_state.recover_pending",side_effect=lambda *a,**k:order.append("recover")), patch.object(delta,"git_sync_main",side_effect=lambda *a:order.append("pull")), patch.object(delta,"wait_for_upstream_locks"), patch.object(delta,"list_remote_release_tags",return_value=set()), patch.object(delta,"prepare_delta_inputs",side_effect=lambda *a:(self.asr,self.archive,{})), patch.object(delta,"detect_asr_delta",side_effect=lambda *a:order.append("detect")):
            self.assertEqual(delta.main(),0)
        self.assertEqual(order,["recover","pull","detect"])

    def test_database_only_comments_get_final_archive_paths(self):
        for path in self.downloads.iterdir():
            self.assertEqual(path.resolve().parent, self.downloads.resolve())
            path.unlink()
        changed = self.detect("archive")
        self.assertEqual(len(changed["videos"]), 1)
        self.assertEqual(len(changed["comments"]), 1)
        record = changed["comments"][0]["entity_record"]
        prefix = f"data/archive/bilibili/{GROUP}/comments/video-10.comments"
        self.assertEqual(set(record["files"]), {prefix + ".json", prefix + ".md"})
        for path in changed["comments"][0]["files"]:
            self.assertTrue(path.is_file())
            self.assertTrue(path.is_relative_to(changed["dl_root"]))
        self.remember("archive", changed)
        self.assertIsNone(self.detect("archive"))

    def test_database_only_entity_revisions_without_download_directory(self):
        with database(self.archive_db) as conn:
            conn.execute("INSERT INTO dynamics(target_id,dynamic_id,text_content,published_at,archived_at) VALUES (?,?,?,?,?)", (GROUP, "20", "old dynamic", "2020-01-01", "2026-01-01"))
            conn.execute("INSERT INTO articles(target_id,cv_id,title,published_at,archived_at) VALUES (?,?,?,?,?)", (GROUP, "30", "old article", "2020-01-01", "2026-01-01"))
        def detect_without_files(name):
            scratch = self.root / name
            scratch.mkdir()
            return delta.detect_archive_delta(self.archive, self.repo, scratch, downloads_root=self.root / "missing-downloads")
        first = detect_without_files("db-only-first")
        for key in ("videos", "dynamics", "articles"):
            self.assertEqual(len(first[key]), 1)
        self.remember("archive", first)
        self.assertIsNone(detect_without_files("db-only-nochange"))
        with database(self.archive_db) as conn:
            conn.execute("UPDATE videos SET title='revised video'")
            conn.execute("UPDATE dynamics SET text_content='revised dynamic'")
            conn.execute("UPDATE articles SET title='revised article'")
        changed = detect_without_files("db-only-revised")
        for key in ("videos", "dynamics", "articles"):
            self.assertEqual(len(changed[key]), 1)
            self.assertEqual(changed[key][0]["operation"], "update")

    def test_resume_only_calls_recovery(self):
        with patch.object(sys,"argv",["package_delta.py","--resume","asr-delta-test","--repo-root",str(self.repo)]), patch("publish_state.recover_pending",return_value=True) as recover, patch.object(delta,"prepare_delta_inputs") as prepare:
            self.assertEqual(delta.main(),0)
        recover.assert_called_once()
        prepare.assert_not_called()


if __name__ == "__main__":
    unittest.main()
