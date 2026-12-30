"""Read-only public admission. Callers own traversal, hashes and cross-file rewrites.

No logging of source strings, filenames or parser exceptions. Binary admission checks
recognizable containers for exposed metadata, not decodability or audiovisual content.
"""
from __future__ import annotations

import html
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
        raise ValueError("unsupported_image")
    else:
        raise ValueError("unknown_image")


def _read_at(stream, pos: int, length: int) -> bytes:
    stream.seek(pos)
    data = stream.read(length)
    if len(data) != length:
        raise ValueError("incomplete_read")
    return data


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
            if head[4:8] == b"ftyp" or head.startswith((b"ID3", b"OggS", b"fLaC", b"\x1aE\xdf\xa3", b"MZ", b"PK\x03\x04")) or (head.startswith(b"RIFF") and head[8:12] in (b"WAVE", b"AVI ")):
                return "pending", None, ["unexpected_container"]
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
                return "excluded", None, ["media"]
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
