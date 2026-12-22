import json
from pathlib import Path
import tempfile
import unittest

from scripts.archive_v2 import ArchiveStore


class AttachmentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = ArchiveStore.initialize(self.root / "store")

    def ingest(self, sequence, files):
        source = self.root / str(sequence)
        for name, data in files.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data.encode() if isinstance(data, str) else data)
        self.store.ingest_tree(
            source,
            platform="bilibili",
            target_id="bili_23191782",
            target_uid="23191782",
            delivery_key=str(sequence),
            sequence=sequence,
            source_kind="test",
            observed_at=f"2026-01-0{sequence + 1}T00:00:00+00:00",
        )

    def attachments(self):
        with self.store.connection() as db:
            return {
                row["item_key"]: json.loads(row["payload_json"])
                for row in db.execute(
                    "SELECT * FROM records WHERE kind IN ('image','subtitle','danmaku')"
                )
            }

    def test_original_tracks_and_metadata_identity(self):
        formats = {
            "ttml": '<tt xmlns="urn:test"><p><span>track</span></p></tt>',
            "srv1": "<transcript><text>track</text></transcript>",
            "srv2": "<timedtext><p>track</p></timedtext>",
            "srv3": "<timedtext><p><s>track</s></p></timedtext>",
            "json3": '{"events":[{"segs":[{"utf8":"tr"},{"utf8":"ack"}]}]}',
            "lrc": "[00:01.00]track",
            "ssa": "[Events]\nDialogue: 0,1,2,3,4,5,6,7,8,track",
        }
        self.ingest(0, {
            **{f"title [wrong].en.{ext}": data for ext, data in formats.items()},
            "title [wrong].info.json": '{"id":"BVgood_p2"}',
            "other [absent].info.json": '{"title":"no identity"}',
            "list.info.json": '{"id":"list","_type":"playlist","playlist_count":0}',
        })
        results = self.attachments()
        self.assertEqual(len(results), len(formats))
        for item in results.values():
            self.assertEqual(item["text"], "track")
            self.assertEqual(item["video_id"], "BVgood_p2")
        with self.store.connection() as db:
            self.assertEqual([r[0] for r in db.execute(
                "SELECT item_key FROM records WHERE kind='video'"
            )], ["BVgood_p2"])
            playlist = db.execute("SELECT payload_json FROM records WHERE kind='playlist'").fetchone()
            self.assertEqual(json.loads(playlist[0])["entry_count"], 0)

    def test_specific_match_and_late_metadata(self):
        cue = "1\n00:00:00,000 --> 00:00:01,000\n普通字幕\n"
        self.ingest(
            0,
            {
                "a/title.part.zh-Hans.srt": cue,
                "a/title.part.zh-Hans.vtt": "WEBVTT\n\n" + cue.replace(",", "."),
                "b/title.part.zh-Hans.srt": cue,
                "a/title.part.jpg": b"cover",
                "other.name [BV123_p3].srt": cue,
            },
        )
        self.ingest(1, {"a/title.part.info.json": '{"id":"BV123_p2"}'})
        results = self.attachments()
        self.assertEqual(len(results), 5)
        for suffix in ("srt", "vtt"):
            entry = results["a/title.part.zh-Hans." + suffix]
            self.assertEqual(entry["language"], "zh-Hans")
            self.assertEqual(entry["video_id"], "BV123_p2")
        self.assertEqual(results["a/title.part.jpg"]["owner_id"], "BV123_p2")
        self.assertEqual(results["b/title.part.zh-Hans.srt"]["video_id"], "")
        self.assertEqual(results["other.name [BV123_p3].srt"]["language"], "")
        self.assertEqual(results["other.name [BV123_p3].srt"]["video_id"], "BV123_p3")
        self.ingest(2, {"a/title.part.zh-Hans.info.json": '{"id":"BV123"}'})
        results = self.attachments()
        self.assertEqual(results["a/title.part.zh-Hans.srt"]["language"], "")
        self.assertEqual(results["a/title.part.zh-Hans.srt"]["video_id"], "BV123")
        self.assertEqual(len(self.store.search("普通字幕")), 4)

    def test_danmaku_time_and_original(self):
        raw = b'<i><d p="2.25,1">one &amp; two</d><d>missing</d><d p="NaN">bad</d></i>'
        self.ingest(0, {"clip.danmaku.xml": raw, "bad.danmaku.xml": b"<i>"})
        self.ingest(1, {"clip.info.json": '{"id":"BV123_p1"}'})
        track = self.attachments()["clip.danmaku.xml"]
        self.assertEqual(track["video_id"], "BV123_p1")
        self.assertEqual([e["seconds"] for e in track["entries"]], [2.25, None, None])
        self.assertEqual(track["entries"][0]["text"], "one & two")
        self.assertEqual(len(self.store.search("missing")), 1)
        with self.store.connection() as db:
            originals = {
                r["relpath"]: self.store.blob_path(r["sha256"]).read_bytes()
                for r in db.execute("SELECT * FROM file_versions WHERE role='danmaku'")
            }
        self.assertEqual(
            originals, {"clip.danmaku.xml": raw, "bad.danmaku.xml": b"<i>"}
        )

    def test_profile_and_inline_images(self):
        self.ingest(
            0,
            {
                "profile/assets/01.jpg": b"avatar",
                "articles/test/images/02.png": b"art",
                "dynamics/test/images/03.gif": b"dyn",
            },
        )
        self.ingest(
            1,
            {
                "profile/profile.json": '{"uid":"23191782","avatar_relpath":"profile/assets/01.jpg"}',
                "articles/test/article.json": '{"cv_id":123}',
                "dynamics/test/dynamic.json": '{"id_str":"45"}',
            },
        )
        results = self.attachments()
        self.assertEqual(results["profile/assets/01.jpg"]["image_kind"], "avatar")
        self.assertEqual(results["profile/assets/01.jpg"]["owner_id"], "23191782")
        self.assertEqual(results["articles/test/images/02.png"]["owner_id"], "123")
        self.assertEqual(results["dynamics/test/images/03.gif"]["owner_id"], "45")
