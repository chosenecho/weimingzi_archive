"""Read-only public admission. Callers own traversal, hashes and cross-file rewrites.

No logging of source strings, filenames or parser exceptions. Binary admission checks
recognizable containers for exposed metadata, not decodability or audiovisual content.
"""
from __future__ import annotations

import html
import io
import json
import math
from pathlib import Path
import re
from urllib.parse import parse_qs, unquote, urlsplit
import zlib

# Exact keys after folding separators and case. "sign" is also a public B站 bio,
# "policy" describes the YouTube comment sample, and "path" is often relative.
_PRIVATE_FIELDS = set("""
cookie cookies cookiefile cookiejar cookiesfrombrowser setcookie sessdata bilijct dedeuserid
headers httpheaders requestheaders responseheaders authorization proxyauthorization
auth xauth authentication credentials credential password passwd secret apikey apisecret
accesskey accesskeyid secretaccesskey clientsecret privatekey token accesstoken
refreshtoken idtoken csrftoken csrf xsrf sessionid sessionkey sessiontoken bearer
sessioncookie sessioncookies signature signedurl tempurl temporaryurl presignedurl
proxy httpsproxy httpproxy proxyurl proxyserver useragent referer
syncruns syncrun syncrunid runid runlog runreport runinfo syncreport runtimeconfig commandline argv
localpath absolutepath workdir statedir tempdir downloaddir cachedir configpath
privatemapping privatesha256 privatepath privatehash rawtopublic
""".lower().split())
_INFO_FIELDS = set("""
manifesturl fragmentbaseurl baseurl fragmenturl downloadurl streamurl playurl
responseurl requesturl hlsurl dashurl playerurl filepath filename tmpfilename
filestomove downloaderoptions postprocessors requestedranges urls httpresponse
extraparamtosegmenturl extraparamtokeyurl hlsmediaplaylistdata
""".split())
_RESOURCES = {
    "formats", "requestedformats", "requesteddownloads", "fragments", "entries",
    "subtitles", "requestedsubtitles", "automaticcaptions",
}

# Match assignments, not casual discussion of cookies, HTTP or passwords.
_SECRET = (
    r"(?:set[-_ ]?)?cookies?|sessdata|bili_jct|dedeuserid|authorization|"
    r"proxy[-_ ]?authorization|credentials?|(?:api|access|private|secret|session)[-_ ]?key|"
    r"(?:client[-_ ]?)?secret|passw(?:or)?d|(?:access|refresh|id|auth|csrf|session|x)?"
    r"[-_ ]?token|session[-_ ]?id|csrf|http_headers|request_headers|response_headers"
)
_QUERY = (
    r"sig(?:nature)?|sign|lsig|upsig|osig|w_rid|wts|deadline|expires?|exp|"
    r"auth(?:_key)?|wssecret|wstime|txsecret|txtime|hdnts|hmac|hashkey|"
    r"policy|key|key-pair-id|x-(?:amz|goog)-[\w-]+|sparams|skey|sid|ip|pot|session|"
    r"accesskeyid|ossaccesskeyid|x-oss-[\w-]+|x-bce-[\w-]+"
)
_ROOTS = r"(?:opt|home|users|root|tmp|var|mnt|srv|private|etc|usr|app|data|volumes|run|windows|workspace|media|storage)"
_LAN_IP = (
    r"(?:(?:10|127|0)\.\d{1,3}|192\.168|169\.254|172\.(?:1[6-9]|2\d|3[01]))"
    r"(?:\.\d{1,3}){2}"
)
_LAN_V6 = r"\[(?:::1|f[cd][0-9a-f]{2}:[0-9a-f:]+|fe80:[0-9a-f:]+)\]"
_RISK = re.compile(
    r"(?<![a-z0-9])[a-z]:[\\/]|\\\\[a-z0-9_.-]+\\|file:/|"
    rf"(?<![\w./])/{_ROOTS}/|"
    r"(?<![\w-])(?:localhost|modal\.run)(?![\w-])|\.(?:internal|local|lan)(?![\w-])|"
    rf"(?<![\d.]){_LAN_IP}(?![\d.])|{_LAN_V6}|"
    r"(?:https?:)?//[^/@\s?#]+@|(?:^|[./])(?:googlevideo\.com|bilivideo\.(?:com|cn))(?:[/?:]|$)|"
    r"(?<![a-z0-9])(?:sync_runs?|private_sha256|private_mapping)(?![a-z0-9])|"
    r"-----BEGIN [\w ]*PRIVATE KEY-----|(?:gh[pousr]_|github_pat_|sk-)[a-z0-9_-]{16,}|"
    r"\beyJ[\w-]{6,}\.[\w-]+\.[\w-]+|\bbearer\s+[a-z0-9+/_.=-]+|\bbasic\s+[a-z0-9+/_.=-]{8,}={1,2}|"
    rf"""(?<![a-z0-9])(?:{_SECRET})["']?\s*[:=：]|[?&#;](?:{_QUERY})=""",
    re.I | re.ASCII,
)
_URL = re.compile(r"""(?:https?:)?//(?!@)[^\s"'<>()[\]]+""", re.I)
_QUERY_IN_PROSE = re.compile(
    rf"""(?:\?|&)(?=(?:[^\s<>"'?#]+&)?(?:{_QUERY})=)[^\s<>"']+""",
    re.I | re.ASCII,
)
# Only free text may use this substitution. A partial hostname, bare host:port,
# userinfo, path, encoded target or malformed URL must not leave a secret suffix.
_INTERNAL = re.compile(
    r"""(?:^|(?<=[\s>"'(（，。！？：；]))"""
    r"(?:localhost|modal\.run|https?://(?:localhost|(?:[\w-]+\.)*modal\.run|"
    rf"(?:[\w-]+\.)+(?:internal|local|lan)|{_LAN_IP}|{_LAN_V6})"
    r"""(?::\d{1,5})?(?:[/?#][^\s"'<>（）。，！？；()]*)?)"""
    r"""(?=$|[\s<"')），。！？；])""",
    re.I | re.ASCII,
)
# Vertical tabs and page breaks occur in real multiline comments.
_CONTROL = re.compile(r"[\x00-\x08\x0e-\x1f\x7f\ud800-\udfff]")
_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})")


def _decoded(text: str) -> str:
    # Handle encoded query names, HTML in articles, escaped JSON in text and
    # nested redirect targets. Refuse unbounded layers of encoding.
    for _ in range(4):
        old = text
        if "%" in text:
            text = unquote(text)
        if "&" in text:
            text = html.unescape(text)
        if "\\" in text:
            text = _ESCAPE.sub(lambda m: chr(int(m[1], 16)), text)
            text = text.replace("\\/", "/").replace('\\"', '"')
        if text == old:
            return text
    return "\0"


_LOCAL = re.compile(rf"^\s*(?:[a-z]:[\\/]|\\\\|file:/|/{_ROOTS}/)", re.I)
_BIO_PATH = re.compile(rf"""(?<!\S)/{_ROOTS}/[^\s"'<>，。！？；]+""", re.I)


def unsafe_text(value: str) -> bool:
    """Check a proposed public string (including a raw key, path or prose)."""
    if value.isalnum():
        return value.lower() == "localhost"
    text = _decoded(value)
    if _CONTROL.search(value) or text == "\0":
        return True
    # A bare percent followed by digits in prose can decode to a control byte.
    # Do not mistake that for binary input. Still test both literal and decoded
    # spellings, including encoded query keys and split credentials.
    if _CONTROL.search(text):
        if "://" in text or "\\u" in value or "&#" in value or "\0" in text:
            return True
        if _RISK.search(_CONTROL.sub("", text)):
            return True
    for hit in _RISK.finditer(text):
        # Hierarchical lecture numbers, e.g. “第0.0.0.12讲”, are not hosts.
        if (hit[0].startswith("0.0.0.") and hit[0] != "0.0.0.0" and hit.end() < len(text)
                and "\u4e00" <= text[hit.end()] <= "\u9fff" and hit.start()
                and "\u4e00" <= text[hit.start()-1] <= "\u9fff"):
            continue
        return True
    return False


def _field(key: str) -> str:
    return re.sub("[^a-z0-9]", "", key.lower())


def _sensitive(key: str) -> bool:
    return key in _PRIVATE_FIELDS or key.endswith(
        ("password", "apikey", "token", "secretkey", "clientsecret", "authorization")
    )


def _private_marker(key: str, value) -> bool:
    if key in ("private", "isprivate", "privateattachment", "thirdpartyprivate"):
        return value not in (False, None, 0, "", "false")
    return key in ("visibility", "access", "availability") and value == "private"


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_key")
        result[key] = value
    return result


def _loads(text: str):
    return json.loads(text, object_pairs_hook=_unique)


def _dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _public_url(url: str) -> str:
    """Keep harmless URLs byte for byte. Never guess a replacement host or path."""
    if not unsafe_text(url):
        return url
    base = re.split("[?#]", url, maxsplit=1)[0]
    if not _URL.fullmatch(base) or unsafe_text(base):
        raise ValueError("unsafe_url")
    return base


def _clean_text(text: str, changes: set[str]) -> str:
    # Some platform comments or profile bios contain embedded control marks.
    # Test for split secrets both with and without a separator, keeping the
    # original content only when neither interpretation carries a risk.
    if _CONTROL.search(text) and not re.search(r"[\ud800-\udfff]", text):
        if not unsafe_text(_CONTROL.sub("", text)) and not unsafe_text(_CONTROL.sub(" ", text)):
            return text
        raise ValueError("unsafe_text")
    if not unsafe_text(text):
        return text
    result = _URL.sub(lambda match: _public_url(match[0]), text)
    # Comments also contain deliberately spaced-out links without a standard
    # scheme. Remove only a delimited query with a recognized private key.
    result = _QUERY_IN_PROSE.sub("[已脱敏]", result)
    if unsafe_text(result):
        raise ValueError("unsafe_text")
    changes.add("url_query")
    return result


def _review(obj, changes: set[str], *, info=False, resource="", links=False):
    """Only rewrite identifiable fields/URLs. Ambiguous prose or keys stop admission."""
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            if not isinstance(key, str):
                raise ValueError("non_string_key")
            name = _field(_decoded(key))
            if _private_marker(name, value):
                raise ValueError("private_material")
            if not links and _sensitive(name):
                changes.add("private_field")
                continue
            if info and (name in _INFO_FIELDS or resource and name == "url"
                         or resource == "fragments" and name == "path"):
                changes.add("download_field")
                continue
            if links:
                if not _URL.fullmatch(key):
                    raise ValueError("invalid_source")
                public_key = _public_url(key)
                if public_key != key:
                    changes.add("url_query")
                if public_key in out:
                    raise ValueError("url_collision")
                key = public_key
            elif unsafe_text(key):
                raise ValueError("unsafe_key")
            if isinstance(value, str) and _LOCAL.match(value):
                changes.add("private_value")
                continue
            if name == "sign" and isinstance(value, str):
                # Public profile bios sometimes quote a local shell path.
                value, n = _BIO_PATH.subn("[已脱敏]", value)
                if n:
                    changes.add("private_value")
            child_resource = name if info and name in _RESOURCES else ""
            if resource in ("subtitles", "requestedsubtitles", "automaticcaptions"):
                child_resource = "track"
            out[key] = _review(value, changes, info=info, resource=child_resource)
        return out
    if isinstance(obj, list):
        return [_review(v, changes, info=info, resource=resource) for v in obj]
    if isinstance(obj, str):
        stripped = obj.strip()
        if stripped.startswith(("{", "[")) and stripped.endswith(("}", "]")):
            try:
                nested = _loads(stripped)
            except json.JSONDecodeError:
                pass  # E.g. a bracketed subtitle cue.
            else:
                reasons = set()
                result = _review(nested, reasons, info=info, resource=resource)
                if reasons:
                    changes.update(reasons)
                    return _dumps(result)
        return _clean_text(obj, changes)
    if obj is None or isinstance(obj, (bool, int)) or isinstance(obj, float) and math.isfinite(obj):
        return obj
    raise ValueError("invalid_json_value")


def ensure_public(value) -> None:
    """Reject unsafe keys or values, including JSON serialized inside strings."""
    changes = set()
    try:
        _review(value, changes)
    except (ValueError, RecursionError, OverflowError):
        raise ValueError("unsafe_public_data") from None
    if changes:
        raise ValueError("unsafe_public_data")


# Bounded metadata inspection. Skip known compressed media payloads.
_MIB = 1024 * 1024
_EDGE = 256 * 1024
_IMAGE_LIMIT = 32 * _MIB
_TEXT_LIMIT = 64 * _MIB
_META_LIMIT = 16 * _MIB
_IMAGES = (".jpg", ".jpeg", ".mpo", ".png", ".gif", ".webp", ".avif", ".bmp")
_MEDIA = (".mp4", ".mkv", ".webm", ".flv", ".mov", ".avi", ".m4a", ".mp3",
          ".opus", ".ogg", ".mka", ".wav", ".flac", ".aac")
_PRINTABLE = re.compile(rb"[\x20-\x7e]{4,}")
_WIDE = re.compile(rb"(?:[\x20-\x7e]\x00){4,}[\x20-\x7e]?")
_TAG = re.compile(
    rb"(?i)(?:^|[^a-z0-9])(?:authorization|set-cookie|sessdata|access[_-]?token|"
    rb"api[_-]?key|password|cookies?|sync_runs|http_headers|token|secret)(?:$|[\x00-\x1f<>])"
)


def _metadata(data: bytes, *, camera=False) -> None:
    """Check delimited field names as well as printable tag values, LE and BE."""
    if _TAG.search(data):
        raise ValueError("unsafe_metadata")
    for pattern in (_PRINTABLE, _WIDE):
        for match in pattern.finditer(data):
            text = match[0].replace(b"\0", b"").decode("ascii")
            # Tiny incidental printable runs in opaque camera telemetry can
            # look like a drive prefix. Continue checking structured EXIF,
            # captions, tag names and plausible path components normally.
            if camera and len(text) <= 5 and re.fullmatch(r".?[A-Za-z]:[\\/].{0,2}", text):
                continue
            if unsafe_text(text) or len(text) <= 64 and _sensitive(_field(text)):
                raise ValueError("unsafe_metadata")


def _image_type(head: bytes) -> str:
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "webp"
    if head[4:12] in (b"ftypavif", b"ftypavis"):
        return "avif"
    return ""


def _jpeg(data: bytes) -> None:
    # Stop at a truncated entropy stream without claiming a complete image.
    # Resuming at the next marker handles progressive scans and MPO frames.
    pos = 2
    while pos < len(data):
        if data[pos] != 255:
            _metadata(data[pos:])  # Nonstandard tail or synthetic fixture.
            return
        pos += 1
        while pos < len(data) and data[pos] == 255:
            pos += 1
        if pos == len(data):
            return
        marker = data[pos]
        pos += 1
        if marker in (0xd8, 0xd9):
            continue
        length = int.from_bytes(data[pos:pos + 2], "big")
        if length < 2 or pos + length > len(data):
            _metadata(data[pos - 1:])
            return
        if 0xe0 <= marker <= 0xef or marker == 0xfe:
            payload = data[pos + 2:pos + length]
            camera = marker in (0xe3, 0xe4) and payload.startswith((b"QTI D", b"ALGO_"))
            _metadata(payload, camera=camera)
        pos += length
        if marker == 0xda:
            next_marker = _JPEG_MARKER.search(data, pos)
            if next_marker is None:
                return
            pos = next_marker.start()


_JPEG_MARKER = re.compile(rb"\xff[^\x00\xd0-\xd7]")


_GALLERY_PATH = re.compile(
    rb'"(originalPath|com\.vivo\.gallery\.photo\.(?:original|base)\.image\.path)"'
    rb'\s*:\s*("(?:[^"\\]|\\.)*")(?=\s*[,}])'
)


def _gallery_copy(data: bytes) -> bytes | None:
    """Only clear known gallery edit-history fields after the JPEG EOI.

    Pad the empty JSON string so that enclosing binary record lengths remain
    exact. Neither compressed pixels nor EXIF segments are reserialized.
    """
    end = data.rfind(b"\xff\xd9")
    if end < 2:
        return None
    tail = data[end + 2:]
    samsung = tail.startswith(b"\x00\x00") and tail.endswith(b"SEFT")
    vivo = tail.startswith(b"streamdata{") and tail.endswith(b"bum!")
    if not samsung and not vivo:
        return None
    output = None
    for match in _GALLERY_PATH.finditer(tail):
        if samsung != (match[1] == b"originalPath"):
            continue
        original = _loads(match[2].decode("utf-8"))
        if not _LOCAL.match(original):
            continue
        if output is None:
            output = bytearray(data)
        start = end + 2 + match.start(2)
        output[start:start + len(match[2])] = b'""'.ljust(len(match[2]))
    return bytes(output) if output is not None else None


def _png(data: bytes) -> None:
    remaining = _META_LIMIT
    pos = 8
    while pos < len(data):
        length = int.from_bytes(data[pos:pos + 4], "big")
        kind = data[pos + 4:pos + 8]
        end = pos + 12 + length
        if end > len(data):
            raise ValueError("invalid_png_chunk")
        if kind == b"IEND":
            if length != 0:
                raise ValueError("invalid_png_end")
            # Some camera PNGs carry a short application trailer after IEND.
            # It is not a PNG chunk. Inspect those bytes separately.
            if len(data) - end > 4096:
                raise ValueError("unknown_metadata")
            _metadata(data[end:])
            return
        if kind not in (b"IDAT", b"fdAT", b"PLTE"):
            payload = data[pos + 8:end - 4]
            if kind in (b"zTXt", b"iTXt", b"iCCP"):
                keyword, sep, payload = payload.partition(b"\0")
                _metadata(keyword)
                compressed = True
                if kind == b"iTXt":
                    if len(payload) < 2 or payload[0] > 1:
                        raise ValueError("invalid_itxt")
                    compressed = bool(payload[0])
                    payload = payload[1:]
                if not sep or not payload.startswith(b"\0"):
                    raise ValueError("invalid_compression")
                payload = payload[1:]
                if kind == b"iTXt":
                    language, translation, payload = payload.split(b"\0", 2)
                    _metadata(language)
                    _metadata(translation)
                if compressed:
                    decoder = zlib.decompressobj()
                    payload = decoder.decompress(payload, remaining + 1)
                    remaining -= len(payload)
                    if remaining < 0 or not decoder.eof or decoder.unused_data:
                        raise ValueError("compressed_text")
            _metadata(payload)
        pos = end


def _gif(data: bytes) -> None:
    def colors(flags):
        return 6 << (flags & 7) if flags & 128 else 0

    if len(data) < 13:
        raise ValueError("invalid_gif")
    pos = 13 + colors(data[10])
    while pos < len(data):
        marker = data[pos]
        if marker == 0x3b:
            _metadata(data[pos + 1:])
            return
        if marker == 0x2c and pos + 10 < len(data):
            pos += 11 + colors(data[pos + 9])  # descriptor, optional palette and LZW size
        elif marker == 0x21:
            pos += 2
        else:
            raise ValueError("invalid_gif")
        metadata = bytearray()
        while pos < len(data) and data[pos]:
            end = pos + 1 + data[pos]
            if marker == 0x21:
                metadata.extend(data[pos + 1:end])
            pos = end
        if pos >= len(data):
            raise ValueError("invalid_subblock")
        _metadata(bytes(metadata))
        pos += 1
    raise ValueError("invalid_gif")


def _image(data: bytes) -> None:
    kind = _image_type(data[:32])
    if kind == "jpeg":
        _jpeg(data)
    elif kind == "png":
        _png(data)
    elif kind == "gif":
        _gif(data)
    elif kind == "webp":
        pos = 12
        while pos < len(data):
            chunk = data[pos:pos + 4]
            length = int.from_bytes(data[pos + 4:pos + 8], "little")
            end = pos + 8 + length
            if end > len(data):
                raise ValueError("invalid_webp")
            if chunk not in (b"VP8 ", b"VP8L", b"ALPH", b"ANMF"):
                _metadata(data[pos + 8:end])
            pos = end + length % 2
    elif kind == "avif":
        _screen_mp4(io.BytesIO(data), len(data))
    else:
        raise ValueError("unknown_image")


def _read_at(stream, pos: int, length: int) -> bytes:
    stream.seek(pos)
    data = stream.read(length)
    if len(data) != length:
        raise ValueError("incomplete_read")
    return data


def _screen_mp4(stream, size: int) -> None:
    """Inspect MP4/M4A metadata, skipping media payloads and sample tables."""
    remaining = _META_LIMIT
    count = 0

    def walk(pos, end, parent=b"", depth=0):
        nonlocal remaining, count
        if depth > 12:
            raise ValueError("metadata_limit")
        while pos < end:
            count += 1
            if count > 32768:
                raise ValueError("metadata_limit")
            header = _read_at(stream, pos, min(end - pos, 16))
            length = int.from_bytes(header[:4], "big")
            name = header[4:8]
            minimum = 8
            if length == 1:
                length = int.from_bytes(header[8:16], "big")
                minimum = 16
            elif length == 0:
                length = end - pos
            if length < minimum or pos + length > end or len(header) < minimum:
                if not depth or end - pos > remaining:
                    raise ValueError("invalid_box")
                # Some QuickTime metadata and synthetic fixtures use raw text.
                _metadata(_read_at(stream, pos, end - pos))
                remaining -= end - pos
                return
            start, pos = pos + minimum, pos + length
            if name in (b"cmov", b"cmvd"):
                raise ValueError("compressed_metadata")
            if name in (b"mdat", b"moof", b"stbl", b"mfra", b"sidx", b"idat"):
                continue
            if name == b"meta":
                walk(start + 4, pos, name, depth + 1)
            elif name in (b"moov", b"trak", b"mdia", b"minf", b"udta", b"ilst", b"----") or parent == b"ilst":
                _metadata(name)
                walk(start, pos, name, depth + 1)
            else:
                remaining -= pos - start
                if remaining < 0:
                    raise ValueError("metadata_limit")
                data = _read_at(stream, start, pos - start)
                if name == b"data" and parent == b"covr":
                    _image(data[8:])
                elif name == b"iinf" and (b"Exif" in data or b"mime" in data):
                    # AVIF item data can point anywhere inside mdat.
                    raise ValueError("external_metadata")
                else:
                    _metadata(data)

    walk(0, size)


_EBML = 0x1A45DFA3
_SEGMENT = 0x18538067
_CLUSTER = 0x1F43B675
_ATTACHED = 0x61A7
_ATTACHMENTS = 0x1941A469
# Matroska Segment metadata, TrackEntry, Tag/SimpleTag, EditionEntry/ChapterAtom,
# ChapterDisplay and AttachedFile. Descend by element size, never by byte search.
_MASTERS = {
    _EBML, _SEGMENT, 0x1549A966, 0x1654AE6B, 0xAE, 0x1254C367, 0x7373, 0x67C8,
    0x1043A770, 0x45B9, 0xB6, 0x80, _ATTACHMENTS, _ATTACHED,
}
_SEGMENT_SKIP = {_CLUSTER, 0x114D9B74, 0x1C53BB6B}  # clusters, SeekHead, Cues


def _vint(data: bytes, *, element_id=False) -> tuple[int, int]:
    if not data or data[0] == 0:
        raise ValueError("invalid_vint")
    width = 9 - data[0].bit_length()
    if len(data) < width or element_id and width > 4:
        raise ValueError("invalid_vint")
    value = int.from_bytes(data[:width], "big")
    if not element_id:
        value -= 1 << (width * 7)
        if value == (1 << (width * 7)) - 1:
            value = -1  # unknown length
    return value, width


def _yt_metadata(obj) -> bool:
    """Require publisher, extractor and an independently matching canonical page."""
    if not isinstance(obj, dict) or obj.get("_type") != "video":
        return False
    version, video_id, page = obj.get("_version"), obj.get("id"), obj.get("webpage_url")
    if not (isinstance(version, dict) and version.get("repository") == "yt-dlp/yt-dlp"
            and isinstance(video_id, str) and video_id and isinstance(page, str)
            and isinstance(obj.get("title"), str) and isinstance(obj.get("formats"), list)):
        return False
    url = urlsplit(page)
    if url.scheme not in ("http", "https") or url.username is not None:
        return False
    query = parse_qs(url.query, keep_blank_values=True)
    extractor = obj.get("extractor_key")
    if extractor == "BiliBili" and url.hostname in ("www.bilibili.com", "bilibili.com"):
        base, suffix, part = video_id.partition("_p")
        return (bool(re.fullmatch(r"BV[a-zA-Z0-9]+|av[0-9]+", base))
                and url.path.rstrip("/") == "/video/" + base
                and (not suffix or part.isdigit() and query.get("p") == [part]))
    if extractor == "Youtube" and url.hostname in ("www.youtube.com", "youtube.com", "m.youtube.com"):
        return url.path == "/watch" and query.get("v") == [video_id]
    return False


def _attachment(fields, prepare: bool) -> tuple[int, bytes] | None:
    _, name = fields.get(0x466E, (0, b""))
    _, mime = fields.get(0x4660, (0, b""))
    offset, data = fields.get(0x465C, (0, b""))
    filename = name.decode("utf-8")
    if _EXCLUDE.search(filename) or _SUSPECT.search(filename) or unsafe_text(filename):
        raise ValueError("private_material")
    kind = _image_type(data[:32])
    if kind in ("jpeg", "png", "gif", "webp") and mime == b"image/" + kind.encode("ascii"):
        _image(data)
        return None
    if name != b"info.json" or mime != b"application/json":
        raise ValueError("unknown_attachment")
    obj = _loads(data.decode("utf-8"))
    if not _yt_metadata(obj):
        raise ValueError("unknown_attachment")
    changes = set()
    clean = _review(obj, changes, info=True, resource="top")
    if not changes:
        return None
    if not prepare:
        raise ValueError("sensitive_embedded_json")
    result = _dumps(clean).encode("utf-8")
    if len(result) > len(data) or not _yt_metadata(clean):
        raise ValueError("unsafe_replacement")
    result = result.ljust(len(data), b" ")
    if _inspect_text(result, "video.info.json", set()) is not None:
        raise ValueError("unsafe_replacement")
    return offset, result


def _crc_edit(stream, crc: int, end: int, edits: list[tuple[int, bytes]]) -> bytes | None:
    """CRC-32 is little-endian and excludes its own first-child element."""
    start = crc + 4
    if end - start > _META_LIMIT:
        raise ValueError("crc_limit")
    original = _read_at(stream, start, end - start)
    expected = int.from_bytes(_read_at(stream, crc, 4), "little")
    if zlib.crc32(original) != expected:
        raise ValueError("crc_mismatch")
    if edits:
        updated = bytearray(original)
        for pos, data in edits:
            if not start <= pos <= end - len(data):
                raise ValueError("invalid_edit")
            updated[pos - start:pos - start + len(data)] = data
        return zlib.crc32(updated).to_bytes(4, "little")


def _screen_mkv(stream, size: int, *, prepare=False, replay=False) -> list[tuple[int, bytes]]:
    remaining = _META_LIMIT
    count = 0
    edits = []
    seen_info = False

    def walk(pos, end, parent, depth=0):
        nonlocal count, remaining, seen_info
        if depth > 20:
            raise ValueError("metadata_limit")
        begin, mark = pos, len(edits)
        crc = None
        fields = {}
        root = []
        while pos < end:
            count += 1
            if count > 100000:
                raise ValueError("metadata_limit")
            header = _read_at(stream, pos, min(12, end - pos))
            kind, n = _vint(header, element_id=True)
            length, m = _vint(header[n:])
            start = pos + n + m
            if length == -1 and kind == _SEGMENT and not prepare:
                length = end - start
            if length < 0 or start + length > end:
                raise ValueError("invalid_element")
            if kind == 0xBF:
                if not parent or pos != begin or length != 4:
                    raise ValueError("invalid_crc")
                crc = start
            pos = start + length
            if kind in (0xBF, 0xEC) or (parent == _SEGMENT and kind in _SEGMENT_SKIP):
                continue
            if parent == 0xAE and kind == 0x63A2:  # TrackEntry.CodecPrivate
                continue
            if not parent:
                root.append(kind)
            if kind in (_SEGMENT, _EBML) and parent:
                raise ValueError("invalid_parent")
            if ((kind == _ATTACHMENTS and parent != _SEGMENT)
                    or (kind == _ATTACHED and parent != _ATTACHMENTS)):
                raise ValueError("invalid_parent")
            if parent == _ATTACHMENTS and kind != _ATTACHED:
                raise ValueError("unknown_attachment")
            if parent == _ATTACHED and (kind in fields or kind not in (0x466E, 0x4660, 0x465C, 0x46AE, 0x467E)):
                raise ValueError("unknown_attachment")
            if kind in _MASTERS:
                walk(start, pos, kind, depth + 1)
                # Only rebuild an already verified public file. Its entire byte
                # stream must still match the frozen SHA-256 before any upload.
                if replay and parent == _SEGMENT and kind == _ATTACHMENTS and edits:
                    break
                continue
            if parent in (0, _SEGMENT) or kind in (0x4485, 0x6944):
                raise ValueError("unknown_metadata")
            remaining -= length
            if remaining < 0:
                raise ValueError("metadata_limit")
            data = _read_at(stream, start, length)
            if parent == _ATTACHED:
                fields[kind] = start, data
            if kind != 0x465C:
                _metadata(data)
            elif parent != _ATTACHED:
                raise ValueError("invalid_parent")

        if not parent and root != [_EBML, _SEGMENT]:
            raise ValueError("invalid_mkv")
        if parent == _ATTACHED:
            result = _attachment(fields, prepare)
            if fields.get(0x466E, (0, b""))[1] == b"info.json":
                if seen_info:
                    raise ValueError("duplicate_info")
                seen_info = True
            if result is not None:
                edits.append(result)
        # Bottom up: an outer CRC covers all changed inner CRC bytes too.
        if crc is not None and parent in (_ATTACHED, _ATTACHMENTS, _SEGMENT):
            replacement = _crc_edit(stream, crc, end, edits[mark:])
            if replacement is not None:
                edits.append((crc, replacement))

    walk(0, size, 0)
    return sorted(edits)


def mkv_edits(path: Path, *, replay=False) -> list[tuple[int, bytes]]:
    """Plan same-length FileData and CRC edits only. Caller must recheck the copy.

    Return [] for a clean, supported file. Reject ambiguous metadata, unknown
    attachments, invalid initial checksums and unknown or oversized CRC ranges.
    replay=True is only for reproducing a pinned, fully screened snapshot.
    It stops after the attachments and does not authorize new content.
    """
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("not_regular")
        with path.open("rb") as stream:
            return _screen_mkv(stream, stream.seek(0, 2), prepare=True, replay=replay)
    except (ValueError, OSError, OverflowError, RecursionError, zlib.error):
        raise ValueError("unsafe_mkv_edit") from None


def _screen_media(stream, size: int, head: bytes) -> None:
    if head[4:8] in (b"ftyp", b"moov", b"mdat", b"wide"):
        _screen_mp4(stream, size)
        return
    if head.startswith(b"\x1aE\xdf\xa3"):
        _screen_mkv(stream, size)
        return
    elif not (head.startswith((b"ID3", b"OggS", b"fLaC", b"FLV"))
              or head.startswith(b"RIFF") and head[8:12] in (b"WAVE", b"AVI ")
              or len(head) >= 2 and head[0] == 255 and head[1] & 0xe0 == 0xe0):
        raise ValueError("unknown_media")
    front = _EDGE
    if head.startswith(b"ID3"):
        if len(head) < 10 or max(head[6:10]) >= 128:
            raise ValueError("invalid_id3")
        length = 0
        for byte in head[6:10]:
            length = length * 128 + byte
        front = max(front, 10 + length)
        if front > _META_LIMIT or length + 10 > size:
            raise ValueError("metadata_limit")
    _metadata(_read_at(stream, 0, min(front, size)))
    if size > front:
        start = max(front - 512, size - _EDGE)
        _metadata(_read_at(stream, start, size - start))


_EXCLUDE = re.compile(
    r"(?:^|/)(?:\.biliyt|\.git|\.state|cookies?|credentials?|secrets?|logs?|reports?|"
    r"(?:third[_-]?party[_-]?)?private|private[_-]?attachments?)(?:[./_-]|$)|"
    r"(?:^|/)(?:\.env|\.netrc|config|failed|sync_runs?|id_rsa|id_ed25519)(?:\.|$)|"
    r"(?:\.private(?:\.|$)|\.(?:part|tmp|log|lock|ytdl|key|pem|p12|db|sqlite3?)(?:-wal|-shm|-journal)?$)",
    re.I,
)
_SUSPECT = re.compile(
    r"(?:^|/)(?:\.{1,2}|third[_-]?party|restricted|confidential|私有|私密)(?:/|$)|"
    r"[\\:*?\"<>|\r\n]|^/|//|[. ](?:/|$)|(?:^|/)(?:con|nul|prn|aux|com\d|lpt\d)(?:\.|/|$)",
    re.I,
)


def _inspect_text(data: bytes, key: str, changes: set[str]) -> bytes | None:
    text = data.decode("utf-8-sig")
    if _CONTROL.search(text):
        comments = key.endswith(("comments.md", ".comments.md")) or (
            "/comments/" in key and key.endswith(".md"))
        if not comments or len(_CONTROL.findall(text)) * 100 > len(text):
            raise ValueError("binary")
    if key.endswith((".json", ".jsonl")):
        lines = key.endswith(".jsonl")
        info = key.endswith(".info.json")
        links = key.endswith("/links.json")
        rows = []
        for line in (text.split("\n") if lines else [text]):
            if lines and not line.strip():
                continue
            obj = _loads(line)
            if (info or links) and not isinstance(obj, dict):
                raise ValueError("invalid_object")
            rows.append(_review(obj, changes, info=info, resource="top" if info else "", links=links))
        if not changes:
            return None
        result = "\n".join(_dumps(row) for row in rows) + "\n"
        ensure_public(rows)
    else:
        if not (text.lstrip().startswith(("{", "[")) and text.rstrip().endswith(("}", "]"))):
            text, count = _INTERNAL.subn("[已脱敏]", text)
            if count:
                changes.add("internal_address")
        result = _review(text, changes)
        if not changes:
            return None
        ensure_public(result)
    return result.encode("utf-8-sig" if data.startswith(b"\xef\xbb\xbf") else "utf-8")


def inspect_file(path: Path, key: str, role: str) -> tuple[str, bytes | None, list[str]]:
    """Return disposition, replacement bytes only when redacted, and safe reason codes."""
    if _SUSPECT.search(key):
        return "pending", None, ["unsafe_path"]
    if _EXCLUDE.search(key):
        return "excluded", None, ["private_or_runtime"]
    if unsafe_text(key):
        return "pending", None, ["unsafe_path"]
    key = key.lower()
    changes = set()
    try:
        if path.is_symlink() or not path.is_file():
            return "pending", None, ["not_regular"]
        with path.open("rb") as stream:
            size = stream.seek(0, 2)
            stream.seek(0)
            head = stream.read(32)
            stream.seek(0)
            image = _image_type(head)
            if image and role in ("video", "audio", "music"):
                raise ValueError("unknown_media")
            if image or key.endswith(_IMAGES) or role in ("image", "thumbnail"):
                if not image or size > _IMAGE_LIMIT:
                    return "pending", None, ["unverified_image"]
                data = _read_at(stream, 0, size)
                copy = _gallery_copy(data) if image == "jpeg" else None
                _image(copy if copy is not None else data)
                if copy is not None:
                    return "redacted", copy, ["gallery_path"]
            elif role in ("video", "audio", "music") or key.endswith(_MEDIA):
                _screen_media(stream, size, head)
            else:
                if size > _TEXT_LIMIT:
                    return "pending", None, ["text_limit"]
                data = stream.read(_TEXT_LIMIT + 1)
                if len(data) != size:
                    return "pending", None, ["changed_size"]
                replacement = _inspect_text(data, key, changes)
                if replacement is not None:
                    return "redacted", replacement, sorted(changes)
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError, OverflowError, zlib.error):
        return "pending", None, ["unreadable"]
    except ValueError as exc:
        if str(exc) in ("url_collision", "unsafe_url", "unsafe_key", "unsafe_text",
                        "private_material", "duplicate_key", "unsafe_metadata",
                        "metadata_limit", "unknown_media", "compressed_text",
                        "unknown_attachment", "unknown_metadata", "sensitive_embedded_json",
                        "crc_mismatch", "crc_limit", "invalid_crc", "duplicate_info"):
            return "pending", None, [str(exc)]
        return "pending", None, ["unverified"]
    return "original", None, []
