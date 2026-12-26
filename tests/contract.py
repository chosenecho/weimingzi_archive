"""Run the upstream fixture through both downstream distribution modes."""

from collections import Counter
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.archive_v2.release import (  # noqa: E402
    ArchiveStore, apply_release, pack_base_release, scan_public_store,
)
from scripts.archive_v2.snapshot import build_public_store  # noqa: E402
from scripts.archive_v2.contract import check_contract  # noqa: E402

UPSTREAM = Path(sys.argv[1]).resolve() if __name__ == "__main__" else None


def upstream(*args):
    subprocess.run(
        ["uv", "run", "--offline", "--frozen", "python", "tests/contract.py", *args],
        cwd=UPSTREAM, check=True,
    )


class Contract(unittest.TestCase):
    def test_roundtrip(self):
        self.assertEqual(check_contract(UPSTREAM)["errors"], [])
        scratch = Path(__file__).resolve().parents[1] / ".state"
        scratch.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=scratch) as work:
            root = Path(work)
            original = root / "original"
            upstream("generate", original)
            private = ArchiveStore.initialize(root / "private")
            for i, target in enumerate(sorted(original.glob("*/*"))):
                private.ingest_tree(
                    target, platform=target.parent.name, target_id=target.name,
                    sequence=i, delivery_key=target.name, observed_at="2026-01-02T03:04:05Z",
                )
            internal = self.restore(root, private, "internal")
            restored = root / "restored"
            for row in internal.current_file_versions():
                path = restored / row["platform"] / row["target_id"] / row["relpath"]
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(internal.blob_path(row["sha256"]), path)
            upstream("verify", original, restored)
            public, _ = build_public_store(internal, root / "projection")
            clean = self.restore(root, public, "public")
            self.assertEqual(len(clean.current_file_versions()), len(internal.current_file_versions()))
            self.assertFalse(scan_public_store(clean)["findings"])
            with clean.connection(read_only=True) as db:
                self.assertIsNone(db.execute("SELECT 1 FROM projection_state").fetchone())
                self.assertEqual(db.execute("SELECT count(*) FROM comments").fetchone()[0], 28)
                rows = list(db.execute("SELECT kind,body,payload_json FROM records"))
            counts = Counter(row["kind"] for row in rows)
            for kind, n in dict(profile=1, collection=1, video=3, dynamic=4, article=1,
                                favorite=1, favorite_item=1, image=5, subtitle=5,
                                danmaku=1, comment_bundle=7).items():
                self.assertEqual(counts[kind], n, counts)
            payloads = [json.loads(r["payload_json"]) for r in rows if r["kind"] == "video"]
            video = next(v for v in payloads if v["id"].endswith("_p1"))
            self.assertIs(video["has_drm"], False)
            self.assertIs(video["playable_in_embed"], True)
            self.assertEqual(video["chapters"][0]["start_time"], 0)
            self.assertEqual(video["aspect_ratio"], 1.78)
            self.assertEqual(video["available_at"], 1700000000)
            self.assertEqual(video["media_type"], "video")
            for store in (private, internal, clean):
                metadata = store.video_metadata(video["id"])
                self.assertEqual(metadata["extension"]["opaque"], "9007199254740993")
                self.assertEqual(metadata["chapters"][0]["title"], "开场")
                self.assertIs(type(metadata["aid"]), int)
                self.assertEqual(
                    {hit["item_key"] for hit in store.search("开场") if hit["kind"] == "video"},
                    {"BV17x411w7KC_p1", "BV17x411w7KC_p2"},
                )
            for kind, body in [("subtitle", "样本"), ("danmaku", "弹幕")]:
                self.assertTrue(any(r["kind"] == kind and r["body"] == body for r in rows))
            for query, suffix in [("字幕检索样本", ".zh.srt"), ("同语异格式", ".zh.vtt"),
                                  ("Multilingual", ".en.vtt"), ("专栏正文内容", "article.json"),
                                  ("最新动态", "dynamic.json"), ("合集一", "collections.json"),
                                  ("UP主亲自回复", "comments/1-170002.json")]:
                self.assertTrue(any(hit["local_path"].endswith(suffix)
                                    for hit in clean.search(query)), query)

    def test_upstream_shapes(self):
        sample = json.loads((UPSTREAM / "tests/fixtures/archive_shapes.json").read_bytes())
        with TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / ".state") as work:
            root = Path(work)
            store = ArchiveStore.initialize(root / "archive")
            post = dict(type=1, oid="52", fetched_at="2025-02-01T00:00:00Z")
            files = {
                "series.info.json": {"_type": "playlist", "id": "series", "title": "观测系列",
                                     "aid": 52, "webpage_url": "https://example.invalid/series"},
                "series.comments.json": dict(post, top=[sample["comment"]]),
                "dynamics/a/comments.json": dict(post, fetched_at="2025-01-01T00:00:00Z",
                                                  pinned=[{"rpid": 101, "content": "过期片段"}]),
                "dynamics/a/dynamic.json": sample["dynamic"],
                "dynamics/b/dynamic.json": sample["forward"],
                "articles/a/article.json": sample["article"],
                "articles/a/article.md": "人工批注\n普通段落",
                "profile/snapshots/a.json": dict(sample["profile"], snapshot_id="s1"),
                ".biliyt/manifests/profile/a.json": sample["manifest"],
            }
            for name, value in files.items():
                path = root / "source" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
            store.ingest_tree(root / "source", platform="bilibili", target_id="bili_23191782",
                              sequence=1, delivery_key="shapes", observed_at="2026-01-01T00:00:00Z")
            for term in ("人工批注", "潮汐观测", "检查水位", "观星直播间", "望远镜指南",
                         "评论图片", "潮位变化图", "测试伙伴", "现场笔记"):
                self.assertTrue(store.search(term), term)
            self.assertFalse(store.search("过期片段"))
            with store.connection(read_only=True) as db:
                self.assertEqual(tuple(db.execute("SELECT item_key,is_pinned FROM current_comment_flags")
                                       .fetchone()), ("video:1:52:101", 1))
                self.assertEqual(db.execute("SELECT count(*) FROM comments").fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT count(*) FROM records WHERE kind='profile'").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT count(*) FROM file_versions WHERE role='private_manifest'")
                                 .fetchone()[0], 1)
            public, _ = build_public_store(store, root / "public")
            self.assertFalse(any(".biliyt/" in r["relpath"] for r in public.current_file_versions()))

    def restore(self, root, store, kind):
        package = root / (kind + "-package")
        destination = root / (kind + "-restore")
        pack_base_release(store, package, tag="archive-v2-base-contract", distribution_kind=kind)
        self.assertFalse(apply_release(destination, package)["unchanged"])
        self.assertTrue(apply_release(destination, package)["unchanged"])
        return ArchiveStore(destination)


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1])
