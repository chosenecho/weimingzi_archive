import unittest
from unittest.mock import Mock

from scripts.archive_v2.content import extract_article, extract_dynamic


class ContentTests(unittest.TestCase):
    def record(self, value, extractor=extract_article):
        store = Mock()
        key = extractor(store, None, None, value)
        store.add_record.assert_called_once()
        record = store.add_record.call_args.kwargs
        self.assertEqual(record["item_key"], key)
        return record

    def test_opus(self):
        nodes = [
            {"node_type": 1, "word": {"words": "前"}},
            {
                "type": "TEXT_NODE_TYPE_RICH",
                "rich": {"orig_text": "链接", "jump_url": "//a"},
            },
            {"formula": {"latex_content": "x^2"}},
            {"emoji": {"text": "[笑]"}},
        ]
        paragraphs = [
            {"para_type": 1, "text": {"nodes": nodes}},
            {"para_type": 4, "text": {"nodes": nodes}},
            {"para_type": 2, "pic": {"pics": [{"url": "/bfs/a"}]}},
            {"para_type": 3},
            {"para_type": 5, "list": {"style": 1, "items": [{"nodes": nodes[:1]}]}},
            {
                "para_type": 6,
                "link_card": {"card": {"title": "卡片", "jump_url": "//b"}},
            },
            {"para_type": 7, "code": {"lang": "python", "content": "if 1:\n    pass"}},
        ]
        modules = [
            {"module_top": {"display": {"album": {"pics": [{"url": "//top"}]}}}},
            {"module_content": {"paragraphs": paragraphs}},
        ]
        for detail in (
            {"content": {"paragraphs": paragraphs}},
            {"modules": modules},
            {"item": {"modules": modules}},
        ):
            record = self.record(
                {
                    "cv_id": 1,
                    "meta": {
                        "summary": "摘要",
                        "words": 42,
                        "origin_image_urls": ["bfs/a"],
                    },
                    "opus_detail": detail,
                    "html_text": "<p>过期</p>",
                }
            )
            payload = record["payload"]
            self.assertEqual(payload["words"], 42)
            self.assertEqual(payload["code_languages"], ["python"])
            self.assertEqual(payload["body_source"], "opus")
            self.assertEqual(
                record["body"],
                "前链接x^2[笑]\n前链接x^2[笑]\n1. 前\n卡片\nif 1:\n    pass",
            )
            self.assertEqual(payload["links"], ["https://a", "https://b"])
            top = [] if "content" in detail else ["https://top"]
            self.assertEqual(
                payload["image_urls"], top + ["https://i0.hdslb.com/bfs/a"]
            )

    def test_legacy_html(self):
        page = """<html><body>广告<div id="read-article-holder"><p>第一&amp;行</p>
            <script>忽略</script><style>忽略</style><div>第二行<img data-src="//pic">
            <a href="//link">链接</a></div></div>推荐</body></html>"""
        payload = self.record(
            {"cv_id": 1, "view": {"content": page, "dyn_id_str": "99"}}
        )["payload"]
        self.assertEqual(payload["body"], "第一&行\n第二行 链接")
        self.assertEqual(payload["opus_id"], "99")
        self.assertEqual(payload["body_source"], "html")
        self.assertEqual(payload["links"], ["https://link"])
        self.assertEqual(payload["image_urls"], ["https://pic"])
        self.assertEqual(
            self.record({"cv_id": 1, "html_text": "<p>正文</p>"})["body"], "正文"
        )

    def test_summary_and_metadata(self):
        for summary, source in [("摘要", "summary"), ("", "metadata")]:
            record = self.record(
                {
                    "cv_id": 1,
                    "meta": {"summary": summary},
                    "html_text": "<html><body>加载失败</body></html>",
                    "opus_detail": {"modules": [{"module_author": {"text": "作者"}}]},
                }
            )
            self.assertEqual(record["payload"]["body_source"], source)
            self.assertEqual(record["payload"]["body"], "")
            self.assertEqual(record["body"], summary)

    def test_dynamic(self):
        dynamic = {
            "desc": {
                "text": "旧",
                "rich_text_nodes": [
                    {"text": "新"},
                    {"orig_text": "文", "jump_url": "//link"},
                ],
            },
            "topic": {"name": "话题"},
            "major": {
                "opus": {"summary": {"text": "摘要"}, "pics": [{"url": "//a"}]},
                "draw": {"items": [{"src": "//b"}]},
                "archive": {
                    "title": "视频",
                    "bvid": "BV1",
                    "desc": "简介",
                    "cover": "//c",
                },
                "article": {"title": "专栏", "covers": ["//d"]},
                "common": {"title": "卡片", "jump_url": "//card"},
            },
        }
        original = {
            "module_author": {"name": "原作者", "mid": 2},
            "module_dynamic": {
                "desc": {"text": "原文"},
                "major": {"common": {"cover": "//e"}},
            },
        }
        record = self.record(
            {
                "id_str": "01",
                "modules": {
                    "module_author": {"name": "转发者"},
                    "module_dynamic": dynamic,
                },
                "orig": {
                    "modules": original,
                    "orig": {
                        "modules": {
                            "module_dynamic": {"major": {"none": {"tips": "不可见"}}}
                        }
                    },
                },
            },
            extract_dynamic,
        )
        payload = record["payload"]
        self.assertEqual(payload["author"], "转发者")
        self.assertEqual(payload["original"]["author_mid"], "2")
        self.assertEqual(payload["original"]["text"], "原文")
        self.assertEqual(payload["text"], "新文\n话题\n摘要\n视频\n简介\n专栏\n卡片")
        self.assertTrue(record["body"].endswith("原作者\n原文\n不可见"))
        self.assertEqual(payload["image_urls"], ["https://" + x for x in "abcde"])
        self.assertEqual(
            payload["links"],
            ["https://link", "https://www.bilibili.com/video/BV1", "https://card"],
        )
