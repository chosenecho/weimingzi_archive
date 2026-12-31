"""GitHub Releases via the existing gh login. Reconcile before retrying writes."""
from __future__ import annotations

import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlencode


def release_text(text: str) -> str:
    """Keep platform handles as plain names. Preserve URLs, mail and code spans."""
    return re.sub(
        r"`+[^`\n]*`+|https?://[^\s<>\])]+|(?<![a-zA-Z0-9_.+%-])@(?=[a-zA-Z0-9_])",
        lambda m: "" if m[0] == "@" else m[0], text,
    )


class _MentionCheck(HTMLParser):
    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        classes = (fields.get("class") or "").split()
        if ("user-mention" in classes or "team-mention" in classes
                or fields.get("data-hovercard-type") in ("user", "team")):
            raise ValueError("GitHub account mention in release notes")


def check_rendered(html: str):
    if not isinstance(html, str) or not html.strip():
        raise ValueError("Missing rendered release notes")
    parser = _MentionCheck()
    parser.feed(html)
    parser.close()


def _positive_id(value: int) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("Invalid GitHub resource ID")
    return value


def _environment() -> dict[str, str]:
    env = os.environ.copy()
    env.pop("GH_DEBUG", None)
    env.pop("DEBUG", None)
    env.update(GH_HOST="github.com", GH_PROMPT_DISABLED="1",
               GH_NO_UPDATE_NOTIFIER="1", GH_PAGER="cat")
    return env


def _command(method: str, endpoint: str, accept: str = "application/vnd.github+json") -> list[str]:
    return ["gh", "api", "--hostname", "github.com", "--method", method,
            "-H", f"Accept: {accept}", endpoint]


def _request(method: str, endpoint: str, *, payload: dict | None = None,
             file: Path | None = None, accept: str = "application/vnd.github+json") -> dict | list:
    args = _command(method, endpoint, accept)
    data = b""
    if file is not None:
        # gh opens the file directly, preserving Content-Length without buffering a volume.
        args.extend(["-H", "Content-Type: application/octet-stream",
                     "--input", str(file.resolve(strict=True))])
    elif payload is not None:
        args.extend(["-H", "Content-Type: application/json", "--input", "-"])
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")

    try:
        result = subprocess.run(args, input=data, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=_environment(),
                                timeout=2400 if file is not None else 120)
    except subprocess.TimeoutExpired:
        raise OSError("GitHub request timed out") from None
    if result.returncode:
        # Never propagate raw CLI diagnostics, request bodies or signed URLs.
        status = re.search(rb"\bHTTP (\d{3})\b", result.stderr)
        detail = f"HTTP {status[1].decode('ascii')}" if status else f"gh exit {result.returncode}"
        raise OSError(f"GitHub {method} failed ({detail})")
    try:
        return json.loads(result.stdout)
    except (UnicodeError, json.JSONDecodeError):
        raise OSError(f"Unreadable GitHub {method} response") from None


def _resource(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Expected a GitHub resource")
    _positive_id(value.get("id"))
    return value


def _release(value: object, rid: int | None = None) -> dict:
    row = _resource(value)
    if rid is not None and row["id"] != rid:
        raise ValueError("Unexpected release ID")
    if not isinstance(row.get("tag_name"), str) or type(row.get("draft")) is not bool:
        raise ValueError("Invalid release metadata")
    return row


def _pages(endpoint: str):
    seen = set()
    page = 1
    while True:
        rows = _request("GET", f"{endpoint}?per_page=100&page={page}")
        if not isinstance(rows, list):
            raise ValueError("Expected a GitHub resource list")
        for row in rows:
            ident = _resource(row)["id"]
            if ident in seen:
                raise OSError("GitHub pagination changed during listing")
            seen.add(ident)
            yield row
        if len(rows) < 100:
            return
        page += 1


class GitHub:
    """One repository on github.com. No implicit retry, overwrite or deletion."""

    def __init__(self, repo: str):
        if not isinstance(repo, str) or not re.fullmatch(
                r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo) or repo.split("/")[1] in (".", ".."):
            raise ValueError("Expected owner/repository")
        self.repo = repo
        self._root = f"/repos/{repo}/releases"

    def find(self, tag: str) -> dict | None:
        # The tag lookup endpoint omits drafts. Multiple drafts must not be guessed at.
        match = None
        for row in _pages(self._root):
            if _release(row)["tag_name"] == tag:
                if match is not None:
                    raise ValueError("Multiple releases for the same tag")
                match = row
        return match

    def create(self, tag: str, revision: str, title: str, body: str) -> dict:
        if title != release_text(title) or body != release_text(body):
            raise ValueError("Unformatted handle in release text")
        payload = dict(tag_name=tag, target_commitish=revision, name=title,
                       body=body, draft=True, prerelease=False)
        row = _release(_request("POST", self._root, payload=payload))
        if not row["draft"] or row["tag_name"] != tag or row.get("target_commitish") != revision:
            raise ValueError("Created draft does not match requested tag or revision")
        return row

    def get(self, rid: int) -> dict:
        return _release(_request("GET", f"{self._root}/{_positive_id(rid)}"), rid)

    def assets(self, rid: int) -> list[dict]:
        return list(_pages(f"{self._root}/{_positive_id(rid)}/assets"))

    def upload(self, rid: int, path: Path) -> dict:
        endpoint = f"https://uploads.github.com{self._root}/{_positive_id(rid)}/assets"
        query = urlencode({"name": path.name})
        row = _resource(_request("POST", f"{endpoint}?{query}", file=path))
        if row.get("name") != path.name or row.get("state") != "uploaded":
            raise ValueError("Unexpected uploaded asset name or state")
        return row

    def _readback(self, aid: int, size: int) -> str:
        endpoint = f"{self._root}/assets/{_positive_id(aid)}"
        args = _command("GET", endpoint, "application/octet-stream")
        digest = hashlib.sha256()
        count = 0
        with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=_environment()) as proc:
            try:
                while chunk := proc.stdout.read(1024 * 1024):
                    count += len(chunk)
                    digest.update(chunk)
                if proc.wait():
                    raise OSError(f"GitHub asset {aid} readback failed")
            finally:
                if proc.poll() is None:
                    proc.kill()
        if count != size:
            raise ValueError(f"Asset {aid} readback size mismatch")
        return digest.hexdigest()

    def verify(self, asset: dict, expected: dict) -> None:
        if not isinstance(asset, dict) or not isinstance(expected, dict):
            raise ValueError("Invalid asset verification arguments")
        name, size, sha = (expected.get(key) for key in ("name", "size", "sha256"))
        if (not isinstance(name, str) or not name or type(size) is not int or size < 0
                or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", sha)):
            raise ValueError("Invalid expected asset metadata")
        if asset.get("state") != "uploaded" or asset.get("name") != name:
            raise ValueError(f"Asset state or name mismatch for {name}")
        if type(asset.get("size")) is not int or asset["size"] != size:
            raise ValueError(f"Asset size mismatch for {name}")
        digest = asset.get("digest")
        if digest is None or digest == "":
            digest = "sha256:" + self._readback(asset.get("id"), size)
        if not isinstance(digest, str) or digest.lower() != "sha256:" + sha.lower():
            raise ValueError(f"Asset SHA-256 mismatch for {name}")

    def publish(self, rid: int, tag: str, *, latest: bool = True) -> dict:
        endpoint = f"{self._root}/{_positive_id(rid)}"
        draft = _release(_request("GET", endpoint, accept="application/vnd.github.html+json"), rid)
        if not draft["draft"] or draft["tag_name"] != tag:
            raise ValueError("Unexpected draft")
        check_rendered(draft.get("body_html"))
        payload = {"draft": False, "tag_name": tag}
        if not latest:
            payload["make_latest"] = "false"
        row = _release(_request("PATCH", endpoint, payload=payload), rid)
        if row["draft"] or row.get("prerelease") is not False:
            raise ValueError("Expected a published, non-prerelease release")
        return row
