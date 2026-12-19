"""Compare parent content independently of the v1 release fingerprints."""
from collections import Counter
from pathlib import PurePosixPath
import re

_FIELDS = {
    "video": ("title", "description", "subtitle_text"),
    "dynamic": ("text_content", "orig_dynamic_id", "orig_text", "markdown_content"),
    "article": ("title", "summary", "text_content", "markdown_content"),
}
_METRICS = re.compile(
    r"- \*\*(?:互动|统计)\*\*[:：]\s*(?:阅读|点赞) [\d,]+"
    r"(?:\s*\|\s*(?:点赞|评论|转发) [\d,]+)+"
)
_ORIGINAL = re.compile(r"> \*\*原作者\*\*[:：].*?\|\s*原链接[:：]\s*(\S+)")


def _text(row, field):
    text = str(row.get(field) or "")
    if field in ("markdown_content", "text_content"):
        lines = []
        for line in text.splitlines():
            line = line.strip()
            if _METRICS.fullmatch(line):
                continue
            author = _ORIGINAL.fullmatch(line)
            lines.append(author[1] if author else line)
        text = "\n".join(lines)
    return " ".join(text.split())


def _attachments(record):
    # JSON and Markdown render the same parent represented by the SQL row.
    return {path: digest for path, digest in record["files"].items()
            if not path.lower().endswith((".json", ".md"))}


def parent_changed(kind, old_row, row, old_record, record) -> bool:
    """Check for missing attachments even when the text already warrants an update."""
    before, after = _attachments(old_record), _attachments(record)
    missing = before.keys() - after.keys()
    if missing:
        # A title edit may move a whole directory. Each replacement must be
        # new, byte-identical and of the same type, including duplicate files.
        def signatures(files, paths):
            return Counter((PurePosixPath(p).suffix.lower(), files[p]) for p in paths)

        if (_text(old_row, "title") == _text(row, "title")
                or signatures(before, missing) - signatures(after, after.keys() - before.keys())):
            raise ValueError(f"Missing archived attachment for {record.get('entity_key', kind)}")
    return before != after or any(_text(old_row, key) != _text(row, key) for key in _FIELDS[kind])
