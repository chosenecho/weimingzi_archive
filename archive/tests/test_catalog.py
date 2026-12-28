import hashlib
import json
import os
import re
import tempfile
import unittest
from pathlib import Path

import catalog


BASE = "archive-base-2026.12.28"
DELTA = "archive-delta-2027.01.01"
BILI = "bilibili/bili_23191782"
YT = "youtube/yt_wujixuanshi"


class CatalogTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.downloads = self.root / "downloads"
        self.db = self.root / "search.sqlite"
        self.dest = self.root / "catalog"
        self.files = {}
        self.items = []

    def file(self, name, role, data, *, target=BILI, lang="", release=BASE, present=True):
        raw = (data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)).encode()
        key = target + "/" + name
        if present:
            path = self.downloads / key
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(raw)
        platform, tid = target.split("/")
        digest = hashlib.sha256(raw).hexdigest()
        part = dict(release=release, volume=role + ".tar", member=key, position=0, offset=512,
                    length=len(raw), sha256=digest)
        self.files[key] = dict(platform=platform, target_id=tid, path=name, role=role, language=lang,
                               size=len(raw), sha256=digest, redacted=False, parts=[part])
        return key

    def item(self, kind, ident, *keys, target=BILI, title="样本", **extra):
        platform, tid = target.split("/")
        self.items.append(dict(platform=platform, target_id=tid, kind=kind,
                               id=ident, files=list(keys), title=title, **extra))

    def build(self):
        return catalog.index(self.db, self.downloads, DELTA, self.files, self.items)

    def hits(self, query, **options):
        result = catalog.search(self.db, query, **options)
        json.dumps(result)
        self.assertEqual(result["tag"], DELTA)
        return result["hits"]

    def test_real_shapes_all_eight_kinds(self):
        info = self.file("one.info.json", "metadata", {"id": "BVab_p2", "title": "柏拉图", "description": "视频简介"})
        sub = self.file("one.ai-zh.srt", "subtitle", "\ufeff1\r\n00:00:00,000 --> 00:00:01,000\r\n字幕对白\r\n2026", lang="ai-zh")
        self.item("video", "BVab_p2", info, sub, url="https://www.bilibili.com/video/BVab?p=2")
        self.file("list.info.json", "metadata", {"id": "BVab", "_type": "playlist", "title": "列表标题"})
        self.file("one.danmaku.xml", "danmaku", "<d>弹幕词条</d>")
        self.file("one.zh.ass", "subtitle", "样式")
        self.file("one.m4a", "audio", "外置音轨", present=False)
        self.file("dynamics/1/dynamic.json", "dynamic", {
            "id_str": "90071992547409939999", "modules": {"module_dynamic": {"desc": {"text": "动态正文"}}},
            "orig": {"modules": {"module_dynamic": {"major": {"music": {"title": "卡片音乐"}}}}}})
        self.file("articles/2/article.json", "article", {
            "cv_id": "2", "meta": {"title": "专栏标题"}, "html_text": "<p>旧文正文</p><script>不要执行</script>"})
        reply = {"rpid_str": "90071992547409931234", "rpid": 5, "content": {"message": "回答出处"}}
        top = {"rpid": 11, "content": {"message": "请问出处"}, "replies": [reply]}
        pack = {"type": 1, "oid": "99", "top": [top], "up_replied": [top],
                "pinned": [{"rpid": 10, "content": {"message": ""}}]}
        self.file("comments/1-99.json", "comment", pack)
        self.file("one.comments.json", "comment", pack)
        self.file("audio/au42/au42.json", "metadata", {"id": 42, "title": "独立音乐", "intro": "音乐简介"})
        self.file("audio/registry.json", "registry", {"items": []})
        self.file("comments/Xy_z.json", "comment", {"id": "Xy_z", "comments": [
            {"id": "C", "parent": "B", "text": "二层回帖"}, {"id": "A", "parent": "root", "text": "主评论"},
            {"id": "B", "parent": "A", "text": "一层回帖"}]}, target=YT)
        self.file("comments/Xy_z.md", "comment", "二层回帖", target=YT)
        self.file("comments/status/Xy_z.json", "comment_status", {"id": "Xy_z", "status": "closed"}, target=YT)
        self.file("comments/empty.json", "comment", {"id": "empty", "comments": []}, target=YT)
        self.file("community/xyz/post.json", "community", {"id": "xyz", "runs": [{"text": "社区"}, {"text": "发言"}]}, target=YT)

        report = self.build()
        self.assertEqual(report["counts"], dict(video=1, subtitle=1, audio=1, dynamic=1,
                                               article=1, community=1, comment=3, youtube_comment=3))
        self.assertTrue(report["coverage"]["complete"])
        self.assertEqual(report["rows"], 12)
        for text, kind in [("柏拉图", "video"), ("视频简介", "video"), ("字幕对白", "subtitle"),
                           ("动态正文", "dynamic"), ("卡片音乐", "dynamic"), ("旧文正文", "article"),
                           ("专栏标题", "article"), ("独立音乐", "audio"), ("音乐简介", "audio"),
                           ("回答出处", "comment"), ("二层回帖", "youtube_comment"), ("社区发言", "community")]:
            with self.subTest(text=text):
                hit, = self.hits(text)
                self.assertEqual(hit["kind"], kind)
                self.assertEqual(hit["tag"], DELTA)
                self.assertIn(hit["key"], self.files)
                self.assertIn(text, hit["snippet"])
        for text in ("不要执行", "列表标题", "弹幕词条", "closed"):
            self.assertFalse(self.hits(text))
        hit, = self.hits("2026")
        self.assertEqual((hit["language"], hit["key"], hit["id"]), ("ai-zh", sub, "BVab_p2"))
        self.assertEqual((hit["object_kind"], hit["object_id"]), ("video", "BVab_p2"))
        self.assertTrue(hit["url"].endswith("?p=2"))
        hit, = self.hits("回答")
        self.assertEqual(hit["id"], "1:99")
        self.assertEqual((hit["comment_id"], hit["root_id"]), ("90071992547409931234", "11"))
        self.assertEqual(set(hit["groups"]), {"top", "up_replied"})
        hit, = self.hits("二层")
        self.assertEqual((hit["id"], hit["parent_id"], hit["root_id"]), ("Xy_z", "B", "A"))
        self.assertEqual(len(self.hits("简介", kinds=["video"])), 1)
        self.assertEqual(len(self.hits("帖", limit=1)), 1)

    def test_opus_and_literal_queries(self):
        self.file("articles/a/article.json", "article", {
            "cv_id": 4, "opus_detail": {"item": {"modules": [{"module_content": {"paragraphs": [
                {"text": {"nodes": [{"word": {"words": "逻辑"}}, {"rich": {"text": "推理"}}]}},
                {"list": {"items": [{"nodes": [{"formula": {"latex_content": "x+y"}}]}]}},
                {"code": {"content": 'A * "quoted" OR %_'}}
            ]}}]}}})
        self.file("articles/b/article.json", "article", {"cv_id": "5", "meta": {"summary": "仅有摘要"}})
        self.build()
        for text in ("逻辑推理", "x+y", '"quoted"', "*", "%_", "仅有摘要"):
            self.assertEqual(len(self.hits(text)), 1)
        self.assertFalse(self.hits("foo OR 逻辑"))
        for query, options in [("", {}), (" ", {}), ("a", {"kinds": ["unknown"]}), ("x", {"limit": -1})]:
            with self.assertRaises(ValueError):
                self.hits(query, **options)

    def test_vtt_partial_and_no_ghost_hits(self):
        missing = self.file("two.info.json", "metadata", {"id": "x"}, present=False)
        self.item("video", "x", missing, title="不可见标题")
        self.file("two.en.vtt", "subtitle", "WEBVTT\n\nNOTE 注释\n\nSTYLE\n样式\n\nREGION\n区域\n\n标识符\n00:01.000 --> 00:02.000 line:90%\n<b>正文</b>\n正文\n")
        result = self.build()
        self.assertFalse(result["coverage"]["complete"])
        self.assertIn("未下载", result["coverage"]["warning"])
        self.assertEqual(result["coverage"]["missing_examples"], [missing])
        self.assertEqual(result["coverage"]["verified"], 1)
        self.assertEqual(catalog.search(self.db, "标题")["coverage"], result["coverage"])
        for text in ("注释", "样式", "区域", "标识符", "不可见标题"):
            self.assertFalse(self.hits(text))
        self.assertEqual(self.hits("正文")[0]["snippet"], "正文")

    def test_article_uses_only_verified_companion(self):
        main = self.file("articles/cv3/article.json", "article", {
            "cv_id": "3", "opus_detail": {"content": {"paragraphs": [
                {"text": {"nodes": [{"word": {"words": "补充段落"}}]}}]}}})
        md = self.file("articles/cv3/article.md", "article", "本地勘误 [引用](https://example.org)")
        self.file("articles/cv4/article.md", "article", "孤立稿件")
        report = self.build()
        self.assertEqual(report["coverage"]["verified"], 2)
        self.assertEqual(report["rows"], 1)
        for text in ("本地勘误", "补充段落"):
            hit, = self.hits(text)
            self.assertEqual((hit["key"], hit["markdown_key"]), (main, md))
        self.assertFalse(self.hits("孤立稿件"))
        self.assertFalse(self.hits("example.org"))
        self.files[md]["sha256"] = "a" * 64
        with self.assertRaisesRegex(ValueError, "摘要"):
            catalog.index(self.root / "other.db", self.downloads, BASE, self.files, [])

    def test_timed_empty_subtitle_is_preserved_and_disclosed(self):
        key = self.file("empty.zh.srt", "subtitle", "1\n00:00:01,065 --> 00:00:06,065\n\n\n")
        report = self.build()
        self.assertEqual(report["counts"]["subtitle"], 1)
        self.assertTrue(report["coverage"]["complete"])
        self.assertEqual(report["coverage"]["empty_subtitles"], [key])
        self.assertFalse(self.hits("065"))
        self.assertFalse(self.hits("1"))

    def test_unrecognized_subtitle_is_not_treated_as_empty(self):
        self.file("invalid.zh.srt", "subtitle", "1\n00:00:01,065 --> 12:\n无效时间轴\n")
        with self.assertRaisesRegex(ValueError, "字幕时间轴"):
            self.build()
        self.assertFalse(self.db.exists())

    def test_subtitles_by_path_and_comment_ids_by_section(self):
        text = "1\n00:00:00,000 --> 00:00:01,000\n两条轨道"
        srt = self.file("one.zh.srt", "subtitle", text, lang="zh")
        vtt = self.file("one.zh.vtt", "subtitle", "WEBVTT\n\n" + text.replace(",", "."), lang="zh")
        self.item("video", "BVxx", srt, vtt)
        for rtype in [1, 14]:
            self.file(f"comments/{rtype}-5.json", "comment", {"type": rtype, "oid": "5",
                      "top": [{"rpid_str": "51", "content": {"message": "相同标识"}}]})
        report = self.build()
        self.assertEqual(report["counts"]["subtitle"], 2)
        self.assertEqual({h["key"] for h in self.hits("轨道")}, {srt, vtt})
        self.assertEqual({h["id"] for h in self.hits("标识")}, {"1:5", "14:5"})

    def test_refuses_bad_hash_and_nonlocal_keys(self):
        key = self.file("demo.info.json", "metadata", {"id": "a"})
        self.files[key]["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "摘要"):
            self.build()
        self.assertFalse(self.db.exists())
        for path in ("../escape.info.json", "/info.json", "d:file.info.json", "part\\name.info.json", "NUL"):
            self.files = {}
            self.file(path, "metadata", {}, present=False)
            with self.assertRaises(ValueError):
                self.build()
        self.assertFalse(self.db.exists())

    def test_link_and_existing_outputs(self):
        self.db.write_text("keep")
        with self.assertRaises(FileExistsError):
            self.build()
        self.assertEqual(self.db.read_text(), "keep")
        self.dest.mkdir()
        (self.dest / "releases.json").write_text("keep")
        with self.assertRaises(FileExistsError):
            catalog.render(self.dest, BASE, {}, [])
        self.assertEqual((self.dest / "releases.json").read_text(), "keep")
        with self.assertRaises(FileNotFoundError):
            catalog.search(self.root / "absent", "测试")
        self.assertFalse((self.root / "absent").exists())
        with self.assertRaises(ValueError):
            catalog.index(self.downloads / "bad.sqlite", self.downloads, BASE, {}, [])

    def test_source_symlink(self):
        key = self.file("one.info.json", "metadata", {"id": "x"}, present=False)
        path = self.downloads / key
        outside = self.root / "outside"
        outside.mkdir()
        (outside / path.name).write_text(json.dumps({"id": "x"}))
        path.parent.parent.mkdir(parents=True)
        if os.name == "nt":
            # No elevated privileges needed for this Windows reparse point.
            import _winapi
            _winapi.CreateJunction(str(outside), str(path.parent))
        else:
            path.parent.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "链接"):
            self.build()
        with self.assertRaises(ValueError):
            catalog.search(path, "测试")
        with self.assertRaises(ValueError):
            catalog.render(path.parent / "catalog", BASE, {}, [])
        self.assertFalse((outside / "catalog").exists())

    def test_status_is_not_a_transcript_and_cross_target_is_rejected(self):
        status = self.file("comments/status/clip.json", "comment_status",
                           {"id": "clip", "status": "top_unavailable"}, target=YT)
        self.item("youtube_comment", "clip", status, target=YT)
        catalog.render(self.dest, BASE, self.files, self.items)
        page = (self.dest / "youtube/unknown-youtube_comment-1.md").read_text(encoding="utf-8")
        self.assertIn("未见评论正文包", page)
        self.assertEqual(self.build()["rows"], 0)
        self.item("comment", "1:2", status)
        with self.assertRaisesRegex(ValueError, "跨目标"):
            catalog.index(self.root / "bad.db", self.downloads, BASE, self.files, self.items)
        with self.assertRaisesRegex(ValueError, "跨目标"):
            catalog.render(self.root / "bad", BASE, self.files, self.items)

    def test_reply_tree_rejected(self):
        for parent in ("missing", "x"):
            self.file("comments/a.json", "comment", {"id": "a", "comments": [{"id": "x", "parent": parent}]}, target=YT)
            with self.assertRaisesRegex(ValueError, "回复链"):
                self.build()
            self.assertFalse(self.db.exists())

    def test_browse_cross_version_segments_and_public_urls(self):
        info = self.file("work.info.json", "metadata", {"_type": "playlist"})
        audio = self.file("two.m4a", "audio", "demo")
        self.files[audio]["redacted"] = True
        part = self.files[audio]["parts"][0]
        part["length"] = 2
        self.files[audio]["parts"].append(dict(part, position=2, volume="extra.tar"))
        sub = self.file("two.zh-CN.srt", "subtitle", "demo", lang="zh-CN", release=DELTA)
        self.file("unassigned.txt", "other", "text", target=YT)
        self.item("work", "BVxx", info, links=[dict(kind="video", id="BVxx_p2")],
                  title="整稿", date="2024-01-02")
        self.item("video", "BVxx_p2", audio, sub, date="2024-01-02",
                  title="课程\n## 假标题 [click](evil) <script>", url="https://www.bilibili.com/video/BVxx?p=2")
        self.item("video", "YT", target=YT, title="token=hide", meta={"path": "C:/secret"},
                  url="https://www.youtube.com/watch?v=YT&token=hide")
        result = catalog.render(self.dest, DELTA, self.files, self.items)
        self.assertEqual(result["ungrouped"], 1)
        self.assertFalse((self.dest / "releases.json").exists())
        home = (self.dest / "README.md").read_text(encoding="utf-8")
        self.assertIn("日期不明", home)
        self.assertIn("2024", home)
        for link in re.findall(r"\]\(([^)]+\.md)\)", home):
            self.assertTrue((self.dest / link).is_file())
        text = "\n".join(p.read_text(encoding="utf-8") for p in self.dest.rglob("*.md"))
        for expected in (f"../../{BASE}/audio.tar", f"../../{DELTA}/subtitle.tar", "zh-CN",
                         "段 2/2", "偏移 2", "BVxx_p2", "未见视频", "脱敏副本", "unassigned.txt",
                         "2024-video-1.md#entry-1", "https://www.bilibili.com/video/BVxx?p=2"):
            self.assertIn(expected, text)
        for forbidden in ("token=hide", "C:/secret", "[click](evil)", "<script>", "## 假标题"):
            self.assertNotIn(forbidden, text)
        public = self.root / "published"
        catalog.render(public, DELTA, self.files, self.items, repo="owner/repo")
        page = (public / "bilibili/2024-video-1.md").read_text(encoding="utf-8")
        self.assertIn(f"https://github.com/owner/repo/releases/download/{BASE}/audio.tar", page)

    def test_pagination_and_invalid_destinations(self):
        for number in range(45):
            self.item("video", str(number))
        catalog.render(self.dest, BASE, {}, self.items)
        self.assertGreater(len(list((self.dest / "bilibili").glob("*.md"))), 1)
        self.assertIn("[下一页](unknown-video-2.md)",
                      (self.dest / "bilibili/unknown-video-1.md").read_text(encoding="utf-8"))
        for repo in ("owner/../repo", "name/a?token=x", "name/a)evil"):
            with self.assertRaises(ValueError):
                catalog.render(self.root / "bad", BASE, {}, [], repo=repo)
