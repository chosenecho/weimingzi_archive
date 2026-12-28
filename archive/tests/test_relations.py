"""Synthetic relation fixtures. Binary assets deliberately have no local source."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from relations import build_items, classify

B = "bilibili/bili_23191782/"
Y = "youtube/yt_wujixuanshi/"


def digest(body):
    return hashlib.sha256(body.encode()).hexdigest()


class RelationsTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.directory = Path(work.name)
        self.files = {}
        self.sources = {}

    def put(self, key, data="x"):
        body = data if isinstance(data, str) else json.dumps(data)
        role, language = classify(key)
        platform, target, path = key.split("/", 2)
        record = {"size": len(body.encode()), "sha256": digest(body)}
        self.files[key] = dict(platform=platform, target_id=target, path=path, role=role,
                               language=language, **record, redacted=False, parts=[])
        if key.endswith((".json", ".jsonl", ".md")):
            file = self.directory / str(len(self.files))
            file.write_bytes(body.encode())
            self.sources[key] = file
        return record

    def build(self, expected=()):
        items, issues = build_items(self.files, self.sources)
        self.issues = issues
        self.assertEqual(set(expected), {r["code"] for r in issues if r["blocking"]}, issues)
        self.assertTrue(all(set(d) == {"key", "code", "blocking"} for d in issues))
        table = {(item["kind"], item["id"]): item for item in items}
        for item in items:
            self.assertTrue(set(item["files"]).issubset(self.files))
            self.assertEqual(sorted(set(item["files"])), item["files"])
            for link in item["links"]:
                self.assertIn((link["kind"], link["id"]), table)
        self.assertNotIn("PRIVATE", json.dumps([items, issues]))
        return table

    def test_roles_and_precedence(self):
        cases = {
            B + "videos/foo.danmaku.xml": "danmaku",
            B + "profile/foo.info.json": "metadata",
            B + "articles/xx/images/01_ffffffffff.png": "image",
            B + "profile/assets/01_ffffffffff.jpg": "image",
            B + "videos/title.comments.json": "comment",
            B + "audio/au4/au4.m4a": "music",
            B + "audio/au4/cover.png": "thumbnail",
            B + "audio/au4/lyrics.lrc": "subtitle",
            B + "comment_images/objects/aa/a.mpo": "image",
            B + "comment_images/checks/file-original-abc.bin": "evidence",
            B + "card_images/links.json": "registry",
            Y + "comments/status/aBC-d_e.json": "comment_status",
            Y + "comments/aBC-d_e.md": "comment",
            Y + "comments/aBC-d_e.info.json": "metadata",
            Y + "community/xyz/post.json": "community",
            Y + "community/xyz/images/a.jpg": "image",
            B + "videos/../s.mp4": "other",
            "youtube/other/a.mp4": "other",
        }
        for key, role in cases.items():
            self.assertEqual(classify(key), (role, ""), key)
        for ext in "srt vtt ass json3 ttml srv3".split():
            self.assertEqual(classify(B + "a.b [BV1].zh-Hans." + ext), ("subtitle", "zh-Hans"))

    def test_three_parts_increment_with_shared_comments(self):
        bv = "BV1ZA411H7oy"
        base = B + "videos/example ["
        self.put(base + bv + "].info.json", {"id": bv, "title": "三节", "_type": "playlist"})
        for n in (1, 2, 3):
            vid = f"{bv}_p{n}"
            stem = base + vid + "]"
            self.put(stem + ".info.json", {"id": vid, "display_id": vid, "playlist_id": bv})
            for ext in (".m4a", ".mkv", ".danmaku.xml", ".jpg"):
                self.put(stem + ext)
            if n < 3:
                self.put(stem + ".ai-zh.srt")
            if n == 1:
                self.put(stem + ".zh-CN.srt")
        self.put(B + "comments/1-331275554.json", {"type": 1, "oid": 331275554, "top": []})
        table = self.build()
        work = table["work", bv]
        self.assertEqual(work["title"], "三节")
        self.assertEqual(work["meta"]["aid"], "331275554")
        self.assertEqual(work["links"][-1], {"kind": "comment", "id": "1:331275554"})
        self.assertEqual([x["id"] for x in work["links"][:-1]], [bv + f"_p{i}" for i in (1, 2, 3)])
        self.assertEqual(sum(len(row["files"]) for row in table.values() if row["kind"] != "comment"), 19)
        new = base + bv + "_p2].zh-CN.srt"
        self.put(new)
        p2 = self.build()["video", bv + "_p2"]
        self.assertIn(new, p2["files"])
        self.assertEqual(len(p2["files"]), 7)
        self.assertEqual(p2["meta"]["part"], 2)

    def test_no_implicit_p1_and_distinct_stems(self):
        bv = "BV1Qm421V7Er"
        self.put(B + "profile/same.en.info.json", {"id": bv, "upload_date": "20250102",
                                                  "title": "https://a.invalid/x?sig=PRIVATE"})
        self.put(B + "profile/same.en.srt")
        self.put(B + "profile/same.info.json", {"id": bv + "_p1"})
        self.put(B + "profile/same.en.ZH.vtt")
        self.put(B + "elsewhere/same.en.vtt")
        self.put(B + "new title [" + bv + "].m4a")
        self.put(B + "orphan.zh.srt")
        self.put(Y + "example.info.json", {"id": "xY_p2"})
        table = self.build()
        self.assertEqual(len(table["video", bv]["files"]), 4)
        self.assertEqual(table["video", bv]["date"], "2025-01-02")
        self.assertEqual(table["video", bv]["meta"]["aid"], "1605827607")
        self.assertEqual(self.files[B + "profile/same.en.srt"]["language"], "")
        self.assertEqual(self.files[B + "profile/same.en.ZH.vtt"]["language"], "ZH")
        self.assertEqual(len(table["video", bv + "_p1"]["files"]), 1)
        self.assertIn(("video", "xY_p2"), table)
        self.assertTrue(any(i["code"] == "unassociated" for i in self.issues))

    def test_bili_replies_multiple_carriers(self):
        self.put(B + "custom/x.info.json", {"id": "BV17x411w7KC_p2", "cid": 99})
        self.put(B + "dynamics/dir/dynamic.json", {"id_str": "92", "orig": {"id_str": "87"},
                                                "basic": {"comment_id_str": "170001", "comment_type": 1}})
        root = {"rpid_str": "99999999999999999999", "rpid": 1, "content": {"message": "PRIVATE"},
                "replies": [{"rpid": 3}, {"rpid": 4, "parent": 3, "member": {"uname": "PRIVATE"}}]}
        data = {"type": 1, "oid": "170001", "top": [root], "up_replied": [root]}
        self.put(B + "custom/x.comments.json", data)
        self.put(B + "custom/x.comments.md")
        self.put(B + "comments/1-170001.json", data)
        table = self.build()
        section = table["comment", "1:170001"]
        self.assertEqual(len(section["files"]), 3)
        self.assertEqual(section["meta"]["count"], 3)
        self.assertEqual(section["meta"]["reply_count"], 2)
        reply = section["meta"]["comments"][2]
        self.assertEqual(reply["groups"], ["up_replied", "top"])
        self.assertEqual(len(reply["occurrences"]), 4)
        self.assertEqual((reply["parent"], reply["root"], reply["depth"]), ("3", root["rpid_str"], 2))
        self.assertEqual(table["dynamic", "92"]["links"], table["work", "BV17x411w7KC"]["links"][-1:])
        self.assertNotIn(("dynamic", "87"), table)

    def test_inconsistent_identity_and_malformed_files(self):
        self.put(B + "bad.info.json", {"id": "BV17x411w7KC", "aid": 17})
        self.put(B + "comments/1-3.json", {"oid": 4, "type": 1})
        self.put(B + "comments/1-2.json", '{"type":1,"oid":2,"oid":4}')
        self.put(B + "profile/profile.json", "{")
        self.put(B + "../bad.json", {})
        self.put(B + "card_images/images.jsonl", "[]\n{")
        self.build({"video_identity_mismatch", "section_mismatch", "invalid_json", "invalid_profile_id",
                    "invalid_key", "invalid_image_record", "invalid_image_jsonl"})

    def test_youtube_deep_tree_and_new_status(self):
        vid = "demoVideo01"
        self.put(Y + "videos/title.info.json", {"id": vid, "channel_id": "ch"})
        rows = [{"id": f"r.{n}", "parent": f"r.{n-1}" if n else "root", "text": "PRIVATE"}
                for n in reversed(range(1300))]
        self.put(Y + "comments/" + vid + ".json",
                 dict(id=vid, channel="ch", at="2025-01-01", comments=rows, pinned=[], top=["r.0"],
                      reply_count=1299, max_depth=1299, received=1301, duplicates=1, not_selected=0,
                      policy={"sort": "top", "top_non_pinned": 50, "unknown": "PRIVATE"}))
        self.put(Y + "comments/" + vid + ".md")
        self.put(Y + "comments/status/" + vid + ".json",
                 dict(id=vid, channel="ch", at="2025-01-02", status="closed", partial=True))
        items = self.build()
        self.assertEqual(items["video", vid]["links"], [{"kind": "youtube_comment", "id": vid}])
        meta = items["youtube_comment", vid]["meta"]
        self.assertEqual(meta["comments"][0]["depth"], 1299)
        self.assertEqual(meta["comments"][0]["root"], "r.0")
        self.assertEqual(meta["status"], "closed")
        self.assertNotEqual(meta["at"], meta["status_at"])
        self.assertTrue(meta["partial"])
        self.assertNotIn("reported", meta)
        self.assertEqual(meta["policy"]["sort"], "top")

    def test_youtube_status_is_not_empty_snapshot(self):
        for state in ("restricted", "closed", "top_unavailable", "empty"):
            self.put(Y + f"comments/status/{state}.json", dict(id=state, status=state))
        self.put(Y + "comments/empty.json", dict(id="empty", comments=[], top=[], pinned=[]))
        table = self.build()
        self.assertEqual(table["youtube_comment", "empty"]["meta"]["count"], 0)
        for state in ("restricted", "closed", "top_unavailable"):
            self.assertNotIn("comments", table["youtube_comment", state]["meta"])

    def test_youtube_bad_parent_cycle_channel_and_counts(self):
        self.put(Y + "comments/v.json", dict(id="v", channel="a", comments=[
            dict(id="a", parent="b"), dict(id="b", parent="a"), dict(id="c", parent="d")],
            received=77, duplicates=0, not_selected=0))
        self.put(Y + "comments/status/v.json", dict(id="v", channel="b", status="saved"))
        self.put(Y + "comments/w.json", dict(id="w", comments=[dict(id="d", parent="root")]))
        self.build({"comment_parent_missing", "comment_cycle", "received_count_mismatch", "channel_mismatch"})

    def test_music_registration_and_missing_assets(self):
        root = B + "audio/"
        detail = self.put(root + "au42/au42.json", {"id": 42, "uid": "7", "title": "song"})
        track = self.put(root + "au42/au42.m4a")
        self.files[root + "au42/au42.m4a"]["sha256"] = ""
        self.put(root + "au43/au43.mp3")
        self.put(B + "dynamics/x/dynamic.json", dict(id_str="93"))
        self.put(B + "comments/14-42.json", {"type": 14, "oid": "42", "top": []})
        entry = dict(id="au42", owner=7, dynamic="93", comment_key="14:42",
                     files={"au42/au42.m4a": track, "au42/au42.json": detail, "au42/cover.jpg": track})
        self.put(root + "registry.json", {"total": 1, "items": [entry]})
        table = self.build()
        self.assertEqual(table["audio", "au42"]["links"], [{"kind": "comment", "id": "14:42"}])
        self.assertEqual(table["audio", "au42"]["meta"]["dynamic"], "93")
        self.assertFalse(table["audio", "au43"]["meta"]["registered"])
        self.assertEqual({i["code"] for i in self.issues}, {"asset_missing", "audio_registry_missing"})
        entry.update(owner="8", comment_key="1:42")
        entry["files"]["au42/au42.json"]["sha256"] = "a" * 64
        entry["files"]["au42/../x"] = track
        self.put(root + "registry.json", {"total": 1, "items": [entry]})
        self.build({"audio_owner_mismatch", "audio_section_mismatch", "asset_mismatch", "invalid_asset_record"})

    def test_profile_collections_article_and_favorite(self):
        self.put(B + "profile/profile.json", dict(uid=23191782, avatar_relpath="profile/assets/a.jpg"))
        self.put(B + "profile/assets/a.jpg")
        self.put(B + "profile/collections.json", [
            {"meta": {"season_id": 1}, "members": [{"aid": 9}, {}, {"aid": 1}]},
            {"series_id": "1"}, {"series_id": "1", "season_id": 1}])
        self.put(B + "favorites/fav_17_title.json", dict(folder={"id": 17}, medias=[{}, {"bvid": "BVother"}]))
        self.put(B + "favorites/index.md")
        self.put(B + "articles/a/article.json", dict(cv_id="3", opus_id=9007199254740993,
                                                  meta={"title": "title", "publish_time": 1700000000,
                                                        "origin_image_urls": ["/bfs/art/a.png"]}))
        sha = hashlib.sha1(b"https://i0.hdslb.com/bfs/art/a.png").hexdigest()[:10]
        self.put(B + f"articles/a/images/08_{sha}.png")
        self.put(B + "articles/a/article.md", "![x](images/a.jpg)")
        self.put(B + "articles/a/images/a.jpg")
        self.put(B + "articles/a/comments.json", {"type": 12, "oid": 3})
        table = self.build()
        self.assertEqual(table["article", "3"]["meta"]["opus_id"], "9007199254740993")
        self.assertEqual(table["article", "3"]["date"], "2023-11-15")
        self.assertEqual(len(table["article", "3"]["files"]), 4)
        self.assertEqual(table["article", "3"]["links"][0]["id"], "12:3")
        self.assertEqual(table["collection", "season:1"]["meta"]["members"], [{"aid": "9"}, {}, {"aid": "1"}])
        self.assertEqual(table["profile", "23191782"]["meta"]["unknown_positions"], [3])
        self.assertEqual(len(table["profile", "23191782"]["links"]), 2)
        self.assertEqual(table["favorite", "17"]["links"], [])
        self.assertNotIn(("work", "BVother"), table)

    def test_shared_comment_image_and_repeated_card(self):
        self.put(B + "comments/1-52.json", {"type": 1, "oid": "52", "top": [{"rpid": 101}]})
        self.put(B + "dynamics/a/dynamic.json", {"id_str": "93", "orig": {"id_str": "200"}})
        urls = ["https://example.org/a?sig=PRIVATE", "https://example.org/b"]
        for scope in ("comment_images", "card_images"):
            root = B + scope + "/"
            path = f"objects/{digest('x')[:2]}/{digest('x')}.mpo"
            record = self.put(root + path)
            rows = [dict(url_sha256=digest(u), path=path, **record) for u in urls]
            self.put(root + "images.jsonl", "\n".join(map(json.dumps, rows)))
            card = ["93", "forwarded", "live"]
            self.put(root + "links.json", {
                u: [card, card] if scope == "card_images" else [dict(section="1:52", rpid=101, position=n)]
                for n, u in enumerate(urls, 1)})
        items = self.build()
        refs = items["comment", "1:52"]["meta"]["images"]
        self.assertEqual(len({r["file"] for r in refs}), 1)
        self.assertEqual([r["url_sha256"] for r in refs], list(map(digest, urls)))
        cards = items["dynamic", "93"]["meta"]["images"]
        self.assertEqual([r["position"] for r in cards], [1, 2, 3, 4])
        self.assertEqual([r["ref_index"] for r in cards], [1, 2, 1, 2])
        self.assertNotIn(("dynamic", "200"), items)

    def test_false_image_reference_does_not_attach_object(self):
        root = B + "comment_images/"
        path = f"objects/{digest('a')[:2]}/{digest('a')}.jpeg"
        record = self.put(root + path, "a")
        url = "https://example.org/a?sig=PRIVATE"
        self.put(root + "links.json", {url: [dict(section="1:52", rpid=101, position=1)]})
        self.put(root + "images.jsonl", dict(url_sha256=digest(url), path=path, **record))
        self.put(B + "comments/1-52.json", dict(type=1, oid=52, top=[
            dict(rpid=101, content={"pictures": [{"img_src": "another"}]})]))
        items = self.build({"comment_image_mismatch"})
        self.assertNotIn(root + path, items["comment", "1:52"]["files"])

    def test_partial_audio_and_image_snapshot(self):
        self.put(B + "partial/BV17x411w7KC.m4a")
        self.put(B + "comment_images/links.json", {
            "https://example.org/a": [dict(section="1:170001", rpid=42, position=1)]})
        table = self.build()
        self.assertEqual(table["work", "BV17x411w7KC"]["links"][-1]["kind"], "comment")
        self.assertNotIn("count", table["comment", "1:170001"]["meta"])
        self.assertEqual(self.issues[0]["code"], "image_source_missing")
        self.assertFalse(self.issues[0]["blocking"])

    def test_bili_missing_selected_parent_and_parent_conflict(self):
        data = dict(type=1, oid=1, pinned=[dict(rpid=99, replies=[dict(rpid=101, parent=100)])])
        self.put(B + "comments/1-1.json", data)
        meta = self.build()["comment", "1:1"]["meta"]
        self.assertEqual(meta["comments"][1]["root"], "99")
        self.assertEqual(meta["comments"][1]["parent"], "100")
        self.assertNotIn("depth", meta["comments"][1])
        self.assertEqual(self.issues[0]["code"], "comment_parent_missing")
        data["top"] = [dict(rpid=99, replies=[dict(rpid=101, parent=99)])]
        self.put(B + "comments/1-1.json", data)
        self.build({"comment_parent_conflict"})

    def test_same_observation_contradictory_status(self):
        at = "2026-12-25T00:00:00+00:00"
        self.put(Y + "comments/v.json", dict(id="v", at=at, comments=[]))
        self.put(Y + "comments/status/v.json", dict(id="v", at=at, status="saved"))
        self.build({"comment_status_mismatch"})

    def test_original_input_order_does_not_change_result(self):
        self.put(B + "new [BV17x411w7KC].m4a")
        self.put(B + "video.info.json", dict(id="BV17x411w7KC", aid=170001))
        self.put(B + "comments/1-170001.json", dict(type=1, oid=170001, top=[dict(rpid=7)]))
        self.put(B + "articles/a/article.md", "summary only")
        result = build_items(self.files, self.sources)
        self.assertEqual(result, build_items(dict(reversed(self.files.items())), self.sources))

    def test_evidence_and_unresolved(self):
        root = B + "comment_images/"
        u = "https://example.org/lost"
        self.put(root + "links.json", {u: [{"section": "1:42", "rpid": 5, "position": 1}]})
        self.assertEqual(self.build()["comment", "1:42"]["meta"]["images"][0]["status"], "unresolved")
        evidence = {}
        for kind in ("original", "preview", "render"):
            path = f"checks/a-{kind}-{digest(kind)}.bin"
            record = self.put(root + path, kind)
            evidence[kind] = dict(path=path, bytes=record["size"], sha256=record["sha256"], decoded=kind != "original")
        saved = self.put(root + "checks/a.json", evidence)
        unavailable = {digest(u): dict(reason="truncated", evidence="checks/a.json", evidence_sha256=saved["sha256"])}
        self.put(root + "unavailable.json", unavailable)
        item = self.build()["comment", "1:42"]
        ref = item["meta"]["images"][0]
        self.assertEqual(set(ref["evidence"]), set(evidence))
        self.assertFalse(ref["evidence"]["original"]["decoded"])
        self.assertEqual(len(item["files"]), 6)
        self.files[root + evidence["original"]["path"]]["size"] += 1
        self.build({"asset_mismatch"})
        self.files[root + "checks/a.json"]["sha256"] = "0" * 64
        self.build({"evidence_mismatch"})

    def test_community_and_unknown_attachment(self):
        root = Y + "community/abc/"
        path = f"images/001-{digest('x')}.png"
        image = self.put(root + path)
        post = dict(channel="channel", id="abc", text="PRIVATE", runs=[{"text": "PRIVATE"}],
                    pictures=[{"url": "PRIVATE"}], images=[dict(position=1, path=path, **image)],
                    attached_kinds=["unfamiliar"])
        self.put(root + "post.json", post)
        self.put(root + "post.md")
        item = self.build()["community", "abc"]
        self.assertEqual(len(item["files"]), 3)
        self.assertEqual(item["meta"]["images"], [{"file": root + path, "position": 1}])
        self.assertEqual(self.issues[0]["code"], "community_attachment")
        post["images"][0]["path"] = "../post.json"
        self.put(root + "post.json", post)
        self.build({"invalid_community_image"})
