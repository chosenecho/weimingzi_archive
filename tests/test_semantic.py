"""Offline cases for automatic archive updates."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from export_policy import sanitized_bytes
from semantic import parent_changed


def changed(kind, before, after, old_files=None, files=None):
    return parent_changed(kind, before, after, {"files": old_files or {}}, {"files": files or {}})


class ParentChanges(unittest.TestCase):
    def test_rendering_and_metadata(self):
        before = dict(title="A", description="a\r\nb", uploader="old", raw_json='{"tags":["x","y"]}')
        after = dict(title="A", description="a\nb", uploader="new", raw_json='{"tags":["y","x"]}',
                     updated_at="now", view_count=100, webpage_url="https://example.com")
        self.assertFalse(changed("video", before, after, {"v.json": "a"}, {"v.json": "b"}))

    def test_post_metadata(self):
        for kind, header in (
            ("dynamic", "- **互动**: 点赞 621 | 评论 193 | 转发 11\n"
                        "> **原作者**: 共利培训-杭州 | 原链接: https://t.bilibili.com/1274134217668689942"),
            ("article", "- **统计**: 阅读 175651 | 点赞 581 | 评论 37"),
        ):
            old = {"markdown_content": header + "\n正文 123"}
            new = {"markdown_content": header.replace("评论 1", "评论 2").replace("点赞 581", "点赞 1")
                   .replace("杭州", "北京") + "\r\n正文 123"}
            self.assertFalse(changed(kind, old, new, {"a.md": "1"}, {"a.md": "2"}))
            new["markdown_content"] += "4"
            self.assertTrue(changed(kind, old, new))

    def test_content(self):
        for kind, key in (("article", "summary"), ("dynamic", "text_content"), ("dynamic", "orig_text"),
                          ("video", "title"), ("video", "description"), ("video", "subtitle_text")):
            self.assertTrue(changed(kind, {key: "A"}, {key: "B"}))

    def test_attachments(self):
        old, new = {"title": "A"}, {"title": "B"}
        files = {"A.srt": "1"}
        self.assertTrue(changed("video", old, old, {}, files))
        self.assertTrue(changed("video", old, old, files, {"A.srt": "2"}))
        self.assertTrue(changed("video", old, new, files, {"B.srt": "1"}))
        for row, updated in ((old, {"B.srt": "1"}), (new, {}), (new, {"B.srt": "2"}),
                             (new, {"B.jpg": "1"})):
            with self.assertRaises(ValueError):
                changed("video", old, row, files, updated)
        with self.assertRaises(ValueError):
            changed("video", old, new, {"A.srt": "1", "A2.srt": "1"}, {"B.srt": "1"})

    def test_export_content(self):
        data = {"view": {"content": "正文", "api_token": "secret", "stats": {"view": 2}},
                "danmaku": [{"text": "comment", "cookies": "secret"}],
                "nested": {"view": 2, "danmaku": 4}, "other": '{"token":"secret"}'}
        result = json.loads(sanitized_bytes(Path("a.json"), json.dumps(data).encode()))
        self.assertEqual(result, {"view": {"content": "正文"}, "danmaku": [{"text": "comment"}],
                                  "nested": {}, "other": "{}"})
        with self.assertRaises(ValueError):
            sanitized_bytes(Path("a.json"), b'{"view":{"content":"http://localhost"}}')
