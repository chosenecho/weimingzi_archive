"""Offline, synthetic public-admission fixtures."""
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zlib

from privacy import ensure_public, inspect_file, mkv_edits, unsafe_text


ROOT = "bilibili/bili_23191782/"
CANARY = "do-not-echo-fixture"
VIDEO = {
    "id": "BVdemo_p2", "_type": "video", "title": "讲座", "extractor_key": "BiliBili",
    "webpage_url": "https://www.bilibili.com/video/BVdemo?p=2",
    "_version": {"repository": "yt-dlp/yt-dlp", "version": "test"},
    "formats": [{"width": 1080, "http_headers": {"Cookie": CANARY}}],
}


def box(kind, payload):
    return (8 + len(payload)).to_bytes(4, "big") + kind + payload


def element(kind, payload):
    width = 1 + len(payload).bit_length() // 7
    length = (1 << (7 * width)) | len(payload)
    return bytes.fromhex(kind) + length.to_bytes(width, "big") + payload


def png_chunk(kind, payload):
    crc = zlib.crc32(kind + payload)
    return len(payload).to_bytes(4, "big") + kind + payload + crc.to_bytes(4, "big")


def riff_chunk(kind, payload):
    return kind + len(payload).to_bytes(4, "little") + payload + bytes(len(payload) % 2)


def checked(payload):
    return element("bf", zlib.crc32(payload).to_bytes(4, "little")) + payload


def info_file(data, name=b"info.json", mime=b"application/json"):
    return element("61a7", checked(element("466e", name) + element("4660", mime) + element("465c", data)))


def video(files, outer=checked):
    attachments = element("1941a469", checked(files))
    body = element("1f43b675", b"AV frames") + attachments + element("1f43b675", b"more frames")
    return element("1a45dfa3", element("4282", b"matroska")) + element("18538067", outer(body))


class AdmissionTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "source"

    def check(self, name, data, expected, role="other"):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.path.write_bytes(data)
        disposition, replacement, reasons = inspect_file(self.path, ROOT + name, role)
        self.assertEqual(disposition, expected, (name, reasons))
        self.assertEqual(self.path.read_bytes(), data)
        self.assertNotIn(CANARY, repr(reasons))
        self.assertEqual(bool(reasons), expected != "original")
        if disposition == "redacted":
            self.assertIsInstance(replacement, bytes)
            self.assertNotIn(CANARY.encode(), replacement)
            self.assertNotEqual(data, replacement)
            self.path.write_bytes(replacement)
            self.assertEqual(inspect_file(self.path, ROOT + name, role), ("original", None, []))
        else:
            self.assertIsNone(replacement)
        return replacement

    def test_info(self):
        url = "https://cdn.invalid/stream/" + CANARY
        info = {
            "id": "demo_p2", "title": "讲座", "webpage_url": "https://example.org/watch?v=demo&p=2",
            "unknown": {"large": 123456789012345678901234, "ok": True, "path": "relative",
                        "url": "https://example.org/reference"},
            "thumbnails": [{"url": "https://example.org/cover.jpg"}],
            "formats": [{"http_headers": {"Cookie": CANARY}, "url": url, "height": 720,
                         "fragments": [{"path": CANARY, "duration": 42}], "manifest_url": url}],
            "requested_formats": [{"url": url, "ext": "mp4"}],
            "automatic_captions": {"zh": [{"url": url, "ext": "vtt"}]},
            "http_headers": {"Accept": CANARY}, "url": url, "filepath": "D:/" + CANARY,
            "sync_runs": [{"key": CANARY}], "_filename": CANARY,
        }
        result = json.loads(self.check("a.info.json", info, "redacted", "metadata"))
        for field in ("id", "title", "webpage_url", "unknown", "thumbnails"):
            self.assertEqual(result[field], info[field])
        self.assertEqual(result["formats"], [{"height": 720, "fragments": [{"duration": 42}]}])
        self.assertEqual(result["requested_formats"], [{"ext": "mp4"}])
        self.assertEqual(result["automatic_captions"], {"zh": [{"ext": "vtt"}]})

    def test_links(self):
        base = "https://cdn.invalid/image.png"
        safe = base + "?size=260&fit=clip"
        ref = [{"section": "1:52", "rpid": "4", "position": 2}]
        mapping = {base + "?signature=" + CANARY: ref, safe: []}
        clean = json.loads(self.check("comment_images/links.json", mapping, "redacted"))
        self.assertEqual(clean, {base: ref, safe: []})
        for collision in (base, base + "?token=fake"):
            self.check("card_images/links.json", {**mapping, collision: []}, "pending")
        self.check("card_images/links.json", {"http://localhost/secret": []}, "pending")
        self.check("card_images/links.json", {safe: [["93", "forwarded", "ugc"]]}, "original")

    def test_nested_json_and_json_lines(self):
        child = {"keep": "重要字段", "x-api-key": CANARY, "extra": "C:\\local\\" + CANARY}
        obj = {"card": json.dumps(child), "desc": {"token": CANARY}, "text": "评论"}
        data = json.dumps(obj).encode() + b'\r\n{"next":7}\r\n'
        result = self.check("rows.jsonl", data, "redacted")
        first, second = map(json.loads, result.splitlines())
        self.assertEqual(json.loads(first["card"]), {"keep": "重要字段"})
        self.assertEqual(first["text"], "评论")
        self.assertEqual(second, {"next": 7})

    def test_prose_and_unknowns(self):
        data = ("正文 ![图](https://img.invalid/i?x-amz-signature=" + CANARY +
                ") [正片](https://www.youtube.com/watch?v=111) 结尾").encode()
        cleaned = self.check("post.md", data, "redacted")
        self.assertEqual(cleaned.decode(), "正文 ![图](https://img.invalid/i) "
                         "[正片](https://www.youtube.com/watch?v=111) 结尾")
        self.check("notes.md", ("Authorization: Bearer " + CANARY).encode(), "pending")
        self.check("sub.srt", b"1\r\n00:00:00,500 --> 00:00:01,000\r\n/opt/work/a\r\n", "pending")
        self.check("future.xyz", "新字段，Cookie 这个概念\r\n".encode(), "original")
        for data in (b"\xfe\xff\x87", b"%PDF-\0\0", b"\x00\x00\x01"):
            self.check("unknown.ext", data, "pending")
        for data in (b'{"token":1,"token":2}', b'{"bad":', b'{"value":NaN}'):
            self.check("a.json", data, "pending")

    def test_danmaku_only_clear_address_boundaries(self):
        for value in ("localhost", "MODAL.RUN", "https://task.modal.run/a?key=do-not-echo-fixture",
                      "http://localhost:8080/status", "http://10.0.0.1:53/a",
                      "https://[::1]:123/test", "https://svc.internal/jobs"):
            text = '<i>\r\n<d p="1.2,1,25">前文，' + value + '。后文</d>\r\n</i>'
            expected = text.replace(value, "[已脱敏]").encode("utf-8-sig")
            data = text.encode("utf-8-sig")
            result = self.check("demo.danmaku.xml", data, "redacted", "danmaku")
            self.assertEqual(result, expected)
            self.path.write_bytes(data)
            self.assertEqual(inspect_file(self.path, ROOT + "demo.danmaku.xml", "danmaku")[2],
                             ["internal_address"])
        for value in ("localhost:8000", "user@localhost", "api.modal.run", "localhost/a",
                      "http://localhost:abc/x", "localhost Cookie: example", "localhost /opt/file",
                      "https://user:fake@localhost/path"):
            self.check("demo.danmaku.xml", ("<d>" + value + "</d>").encode(), "pending", "danmaku")
        self.check("demo.danmaku.xml", b"<d>mylocalhostword</d>", "original", "danmaku")
        self.check("comment_images/links.json", {"https://task.modal.run/image": []}, "pending")
        self.check("tags.json", {"localhost": CANARY}, "pending")
        self.check("demo.md", b"[link](http://localhost/a) and modal.run", "redacted")

    def test_normal_content(self):
        comment = {"author": "作者", "sign": "个人签名", "policy": {"sort": "top"},
                   "at": "2026-02-01T12:00:00+00:00", "is_pinned": True, "status": "restricted",
                   "text": "我说的 token 和 cookie 是术语 [doge]，不是值。", "id": "test_A1",
                   "url": "//i0.hdslb.com/bfs/archive/abc.jpg", "path": "images/01.jpg",
                   "images": [{"url_sha256": "a" * 64, "sha256": "1" * 64, "size": 30}]}
        self.check("comments/test_A1.json", comment, "original", "comment")
        ensure_public(comment)
        for value in ("https://www.youtube.com/@someone", "10.0.3", "00:00:13.123",
                      "1:12", "archive-base-2026.12.28", "images/01.png"):
            self.assertFalse(unsafe_text(value), value)

    def test_public_structure(self):
        for obj in ({"x": [{"clientSecret": CANARY}]}, {"private_sha256": CANARY},
                    {"session_cookie": CANARY}, {"X-Auth-Token": CANARY}, {"run_info": {}},
                    {"pa%73sword": CANARY}, {"note": "Bearer test"},
                    {"some": json.dumps({"PASSWORD": CANARY})}, {"D:/test": 4},
                    {"role": "test", "next": {"http_headers": {}}},
                    {"https://example.org/a?token=x": []}, {"path": "http://127.0.0.1/a"},
                    [float("inf")], {"credentials": None}):
            with self.subTest(keys=type(obj)), self.assertRaises(ValueError) as error:
                ensure_public(obj)
            self.assertNotIn(CANARY, str(error.exception))

    def test_sensitive_strings(self):
        for text in (r"C:\a\b", "D:/foo", r"\\server\share\file", "已安装在/opt/archive",
                     "http://box.modal.run/a", "https://a:b@foo.invalid", "file:///mnt/xyz",
                     "http://192.168.1.4", "localhost", "http://[::1]:3000/",
                     "https://cdn.invalid/a?%73ig=fake", "?a=1&amp;w_rid=test",
                     "SESSDATA=fake", "Authorization: Basic fake", "sync_runs",
                     "https://cdn.invalid/?next=https%3A%2F%2Fa.invalid%2F%3Ftoken%3Dtest"):
            self.assertTrue(unsafe_text(text), text)

    def test_no_open_for_prohibited_paths(self):
        for name in ("cookies.txt", ".biliyt/manifests/a.json", "third_party_private/abc.pdf",
                     "config.yaml", "failed.jsonl", "draft.mp4.part", ".env", "cache.db-wal"):
            self.assertEqual(inspect_file(self.path, ROOT + name, "other")[0], "excluded", name)
        for name in ("../folder", "a/C:/secret.txt", "token=fake.jpg", "a/aux.txt",
                     "a//b", "third_party/unknown.dat"):
            self.assertEqual(inspect_file(self.path, ROOT + name, "other")[0], "pending", name)
        self.check("attachment.json", {"visibility": "private", "data": CANARY}, "pending")

    def test_images_and_evidence(self):
        jpeg = b"\xff\xd8\xff\xe1\x00\x0aExif\x00\x00MPF\x00\xff"
        for name, role in (("comment_images/objects/aa/a.mpo", "image"),
                           ("comment_images/checks/item-original-abc.bin", "evidence")):
            self.check(name, jpeg, "original", role)
            self.check(name, jpeg + b"Cookie: FAKE", "pending", role)
        self.check("cover.jpg", b"not an image", "pending")
        self.check("cover.png", b"\x89PNG\r\n\x1a\n\0\0\0\0zTXt1234", "pending")

    def test_media(self):
        self.check("movie.mkv", b"\x1aE\xdf\xa3" + bytes(100), "pending", "video")
        self.check("movie.mkv", b"\xff\xd8\xff\xd9", "pending", "video")
        for magic, name, role in ((b"ID3\x04\0\0\0\0\0\0", "song.mp3", "music"),
                                  (b"fLaC", "song.flac", "audio")):
            self.check(name, magic + b"\0" * 100, "original", role)
            self.check(name, magic + b"\0" * 600000 + b"SESSDATA=fake", "pending", role)
            self.check(name, magic + b"\0" + "D:\\example\\work".encode("utf-16"), "pending", role)
        self.check("fake.mp4", b"\x00\x01\x02", "pending", "video")

    def test_jpeg_mpo_and_partial_scan(self):
        scan = b"\xff\xda\x00\x02" + b"Cookie: example" + b"\xff\x00"
        first = b"\xff\xd8\xff\xe0\x00\x07JFIF\0" + scan
        self.check("truncated.bin", first, "original", "evidence")
        self.check("image.mpo", first + b"\xff\xd9" + first + b"\xff\xd9", "original", "image")
        comment = b"\xff\xfe\x00\x0e" + b"Cookie: test"
        self.check("bad.jpg", first + comment + scan + b"\xff\xd9", "pending", "image")
        self.check("bad.mpo", first + b"\xff\xd9\xff\xd8" + comment + scan, "pending", "image")

    def test_png_compressed_text(self):
        base = b"\x89PNG\r\n\x1a\n" + png_chunk(b"IDAT", b"Authorization: fake")
        for kind, prefix in ((b"zTXt", b"note\0\0"), (b"iTXt", b"note\0\x01\0zh\0\0")):
            for raw, result in ((b"caption", "original"), (b"Cookie: secret", "pending")):
                image = base + png_chunk(kind, prefix + zlib.compress(raw)) + png_chunk(b"IEND", b"")
                self.check("photo.png", image, result, "image")
            self.check("photo.png", base + png_chunk(kind, prefix + b"bad"), "pending")
            with patch("privacy._META_LIMIT", 100):
                large = png_chunk(kind, prefix + zlib.compress(bytes(101)))
                self.check("photo.png", base + large, "pending")
        self.check("photo.png", base + png_chunk(b"tEXt", b"Api-Key\0value"), "pending")

    def test_webp_and_gif(self):
        payload = b"Cookie: fixture"
        webp = b"WEBP" + riff_chunk(b"VP8 ", payload)
        self.check("a.webp", riff_chunk(b"RIFF", webp), "original")
        self.check("a.webp", riff_chunk(b"RIFF", webp + riff_chunk(b"XMP ", payload)), "pending")
        gif = b"GIF89a" + bytes(7) + b"," + bytes(9) + b"\x02" + bytes([len(payload)]) + payload + b"\0"
        self.check("a.gif", gif + b";", "original")
        self.check("a.gif", gif + b"!\xfe\x03Coo\x09kie: test\0;", "pending")

    def test_mkv_structure(self):
        def mkv(*metadata):
            data = element("1f43b675", b"Cookie: fake" + bytes(550000))
            return element("1a45dfa3", element("4282", b"matroska")) + element(
                "18538067", data + b"".join(metadata) + data)

        def tag(name, value):
            fields = element("45a3", name) + element("4487", value)
            return element("1254c367", element("7373", element("67c8", fields)))

        self.check("test.mkv", mkv(tag(b"TITLE", b"Episode 1")), "original")
        for meta in (tag(b"Cookie", b"test"), tag(b"NOTE", b"C:\\example\\private"),
                     element("1549a966", element("7ba9", b"SESSDATA=fake")),
                     element("1043a770", element("45b9", element("b6", element("80", element("85", b"/opt/a"))))),
                     element("1941a469", element("61a7", element("465c", b"opaque"))),
                     element("1254c367", element("7373", element("67c8", element("4485", b"\xff")))),
                     element("fe", b"unsupported")):
            self.check("test.mkv", mkv(meta), "pending")

    def test_mp4_nested_metadata(self):
        def mp4(key, value):
            item = box(b"----", box(b"name", bytes(4) + key) + box(b"data", bytes(8) + value))
            tags = box(b"udta", box(b"meta", bytes(4) + box(b"ilst", item)))
            return box(b"ftyp", b"isom") + box(b"moov", tags) + box(b"mdat", b"Cookie: fake")

        self.check("test.m4a", mp4(b"artist", b"Author"), "original", "music")
        self.check("test.m4a", mp4(b"Authorization", b"other"), "pending", "music")
        self.check("test.m4a", mp4(b"title", b"Bearer dummy1234"), "pending", "music")

    def test_mkv_embedded_images_and_info(self):
        def attachment(data, name, mime):
            fields = element("466e", name) + element("4660", mime) + element("465c", data)
            attachment = element("1941a469", element("61a7", fields))
            return element("1a45dfa3", b"") + element("18538067", attachment)

        def image(data, name=b"cover.jpg"):
            return attachment(data, name, b"image/jpeg")

        jpeg = b"\xff\xd8\xff\xda\x00\x02Cookie: fake\xff\xd9"
        self.check("video.mkv", image(jpeg), "original")
        self.check("video.mkv", image(jpeg, b"private.jpg"), "pending")
        self.check("video.mkv", image(b"\xff\xd8\xff\xfe\x00\x0eCookie: test\xff\xd9"), "pending")
        self.check("video.mkv", image(b"opaque"), "pending")
        safe = dict(VIDEO, formats=[{"width": 1080}])
        safe_attachment = attachment(json.dumps(safe).encode(), b"info.json", b"application/json")
        self.check("video.mkv", safe_attachment, "original")
        for risky in ({"http_headers": {"Cookie": CANARY}}, {"url": "https://cdn.invalid/a?sig=" + CANARY}):
            embedded = dict(VIDEO, formats=[risky])
            source = attachment(json.dumps(embedded).encode(), b"info.json", b"application/json")
            self.check("video.mkv", source, "pending")
            self.assertEqual(inspect_file(self.path, ROOT + "video.mkv", "video")[2],
                             ["sensitive_embedded_json"])

    def test_mkv_equal_length_nested_crc(self):
        for info in (VIDEO, dict(VIDEO, id="abcdefghijk", extractor_key="Youtube",
                                 webpage_url="https://www.youtube.com/watch?v=abcdefghijk")):
            original = json.dumps(info).encode()
            source = video(info_file(original))
            self.path.write_bytes(source)
            edits = mkv_edits(self.path)
            self.assertEqual(self.path.read_bytes(), source)
            self.assertEqual([len(data) for _, data in edits], [4, 4, 4, len(original)])
            self.assertEqual(edits[-1][0], source.index(original))
            self.assertEqual(json.loads(edits[-1][1]), dict(info, formats=[{"width": 1080}]))
            self.assertTrue(edits[-1][1].endswith(b" "))
            patched = bytearray(source)
            for pos, data in edits:
                patched[pos:pos + len(data)] = data
            self.assertEqual(patched, video(info_file(edits[-1][1])))
            self.assertNotIn(CANARY.encode(), patched)
            self.check("movie.mkv", bytes(patched), "original", "video")
            self.assertEqual(mkv_edits(self.path), [])

    def test_mkv_reject_ambiguous_or_unverifiable(self):
        payload = json.dumps(VIDEO).encode()
        original = info_file(payload)
        broken = bytearray(original)
        broken[-4] ^= 1
        for file in (info_file(payload, name=b"other.json"), info_file(payload, mime=b"text/plain"),
                     original + info_file(b"unknown", name=b"other"), original + original,
                     bytes(broken), info_file(b'{"id":"demo","formats":[{}]}'),
                     info_file(json.dumps(dict(VIDEO, id="BVdemo_p3")).encode()),
                     info_file(json.dumps(dict(VIDEO, _version={})).encode())):
            self.path.write_bytes(video(file))
            with self.assertRaisesRegex(ValueError, "^unsafe_mkv_edit$"):
                mkv_edits(self.path)
        for outer in (lambda data: element("bf", bytes(4)) + data,
                      lambda data: data + element("bf", bytes(4)),
                      lambda data: element("bf", b"err") + data):
            self.path.write_bytes(video(original, outer))
            with self.assertRaises(ValueError):
                mkv_edits(self.path)
        self.path.write_bytes(video(original, lambda data: checked(data + element("1f43b675", bytes(2048)))))
        with patch("privacy._META_LIMIT", 1024), self.assertRaises(ValueError):
            mkv_edits(self.path)

    def test_mkv_large_offset_virtual_cluster(self):
        # No large fixture or sparse file on disk. Only the EBML headers and
        # trailing metadata are readable. Any read of the cluster body fails.
        original = json.dumps(VIDEO).encode()
        suffix = element("1941a469", checked(info_file(original)))
        length = 2**32 + 4096
        cluster = bytes.fromhex("1f43b675") + ((1 << 35) | length).to_bytes(5, "big")
        segment_size = len(cluster) + length + len(suffix)
        prefix = (element("1a45dfa3", b"") + bytes.fromhex("18538067")
                  + ((1 << 35) | segment_size).to_bytes(5, "big") + cluster)
        offset = len(prefix) + length

        class VirtualMKV(io.BytesIO):
            def seek(self, pos, whence=0):
                if whence == 2:
                    return offset + len(suffix)
                self.pos = pos
                return pos

            def read(self, n=-1):
                if n < 0 or len(prefix) <= self.pos < offset:
                    raise AssertionError("read media payload")
                if self.pos < len(prefix):
                    return (prefix + bytes(12))[self.pos:self.pos + n]
                start = self.pos - offset
                return suffix[start:start + n]

        self.path.write_bytes(b"")
        with patch.object(Path, "open", return_value=VirtualMKV()):
            edits = mkv_edits(self.path)
        self.assertEqual(edits[-1][0], offset + suffix.index(original))
        self.assertTrue(all(pos > 2**32 for pos, _ in edits))

    def test_mp4_mid_file_and_limited_io(self):
        start = box(b"ftyp", b"isom") + box(b"mdat", b"\0" * 700000)
        end = box(b"mdat", b"\0" * 700000)
        self.check("track.m4a", start + box(b"moov", b"/home/operator/a") + end, "pending", "audio")
        self.check("track.m4a", start + box(b"moov", b"test") + end, "original", "audio")
        self.check("bad.mp4", box(b"ftyp", b"isom") + b"\xff" * 18, "pending", "video")

        class Counted(io.BytesIO):
            count = 0

            def read(self, n=-1):
                if n < 0:
                    raise AssertionError("unbounded read")
                data = super().read(n)
                self.count += len(data)
                return data

        stream = Counted(element("1a45dfa3", b"") +
                         element("18538067", element("1f43b675", bytes(2 * 1024 * 1024))))
        with patch.object(Path, "open", return_value=stream):
            self.assertEqual(inspect_file(self.path, ROOT + "movie.mkv", "video")[0], "original")
        self.assertLess(stream.count, 1024 * 1024)
