"""Standalone contract check for archive CLI and separately installed ops scripts."""

import hashlib
from http.client import HTTPException
from pathlib import Path
import urllib.request

URL = "https://raw.githubusercontent.com/chosenecho/biliyt-archiver/main/DATA_CONTRACT.md"
API = "https://api.github.com/repos/chosenecho/biliyt-archiver/contents/DATA_CONTRACT.md?ref=main"
MAX_BYTES = 2 * 1024 * 1024


def _check_document(stream, expected):
    with stream:
        raw = stream.read(MAX_BYTES + 1)
    if not raw or len(raw) > MAX_BYTES:
        raise ValueError("Invalid contract size")
    digest = hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()
    return {"status": "ok" if digest == expected else "changed", "sha256": digest}


def _remote_document(expected):
    request = urllib.request.Request(API, headers={"Accept": "application/vnd.github.raw+json"})
    for source, endpoint in (("api", request), ("raw", URL)):
        try:
            document = _check_document(urllib.request.urlopen(endpoint, timeout=12), expected)
            return dict(document, source=source)
        except (OSError, HTTPException, ValueError):
            continue
    return {"status": "unavailable"}


def check_sources(upstream: Path, *, online, expected, version, commit):
    """Compare each source independently. Never leak file paths or HTTP diagnostics."""
    sources = {"local": lambda: _check_document((upstream / "DATA_CONTRACT.md").open("rb"), expected)}
    if online:
        sources["main"] = lambda: _remote_document(expected)
    result = {"expected": version, "commit": commit, "sha256": expected, "errors": []}
    for name, read in sources.items():
        try:
            result[name] = read()
        except (OSError, HTTPException, ValueError):
            result[name] = {"status": "unavailable"}
        if result[name]["status"] != "ok":
            result["errors"].append("contract " + name + " " + result[name]["status"])
    return result
