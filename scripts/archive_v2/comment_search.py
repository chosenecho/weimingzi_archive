"""Search a single representative per comment while retaining every observation."""

import json

from .extract import _dict, _list, _string


def enriched_text(body, payload):
    content = _dict(payload.get("content"))
    terms = [body]
    if _list(content.get("pictures")):
        terms.append("评论图片")
    for key, field in (("jump_url", "title"), ("emote", "text")):
        for label, entry in _dict(content.get(key)).items():
            terms.append(_string(_dict(entry).get(field)) or (label if key == "emote" else ""))
    names = [_dict(member).get("uname") for member in _list(content.get("members"))]
    for field in ("at_name_to_mid", "at_name_to_mid_str"):
        names.extend(_dict(content.get(field)))
    terms.extend("@" + name for name in names if isinstance(name, str) and name)
    return "\n".join(dict.fromkeys(t for t in terms if t and (t == body or t not in body)))


def comment_documents(db, wanted=None):
    for row in db.execute("""
        SELECT w.target_id,w.item_key,w.legacy,c.body,c.payload_json,f.relpath,
               l.body AS old_body,l.source_id
        FROM current_comment_flags w
        LEFT JOIN comments c ON NOT w.legacy AND c.id=w.observation
        LEFT JOIN file_versions f ON f.id=c.file_version_id
        LEFT JOIN legacy_observations l ON w.legacy AND l.id=w.observation
    """):
        target, key = row["target_id"], row["item_key"]
        if wanted is not None and (target, key.partition(":")[2]) not in wanted:
            continue
        if row["legacy"]:
            body, path = row["old_body"], f"legacy-db:{row['source_id']}"
            context = {}
        else:
            payload = json.loads(row["payload_json"])
            context = _dict(payload.get("_archive_v2"))
            body, path = enriched_text(row["body"], payload), row["relpath"]
        yield (target, "comment", key, _string(context.get("carrier_title")), body,
               _string(context.get("source_url")), "", path)


def refresh_comments(store, db, keys):
    wanted = {(target, key.partition(":")[2]) for _, target, key in keys}
    stale = {(t, k) for t, k in db.execute(
        "SELECT target_id,item_key FROM search_keys WHERE kind='comment'"
    ) if (t, k.partition(":")[2]) in wanted}
    for doc in comment_documents(db, wanted):
        target, kind, key = doc[:3]
        stale.discard((target, key))
        store.put_search_row(db, target_id=target, kind=kind, item_key=key,
                             values=store._search_values(doc))
    for target, key in stale:
        store.put_search_row(db, target_id=target, kind="comment", item_key=key, values=None)
