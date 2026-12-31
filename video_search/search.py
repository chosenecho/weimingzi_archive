"""Read-only retrieval for polished manuscripts."""
import heapq
from math import log, sqrt
from collections import Counter, defaultdict
from datetime import date

from build_index import grams


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"Expected integer in {low}..{high}")
    return value


def closest(text, terms):
    hits = []
    for term in terms:
        pos = text.find(term)
        while pos >= 0:
            hits.append((pos, term))
            pos = text.find(term, pos + 1)
    hits.sort()
    counts = Counter()
    left = 0
    best = (len(text)+1, 0)
    for end, term in hits:
        counts[term] += 1
        while len(counts) == len(terms):
            start, word = hits[left]
            best = min(best, (end-start, start))
            counts[word] -= 1
            if not counts[word]:
                del counts[word]
            left += 1
    return best


def excerpt(text, pos, span, words, size=140):
    """Keep a verbatim window around the closest group of matching terms."""
    if len(text) <= size:
        return text
    # Case folding can expand a character, e.g. ß becomes ss.
    if len(text.casefold()) != len(text):
        offset = 0
        for i, char in enumerate(text):
            offset += len(char.casefold())
            if offset > pos:
                pos = i
                break
    padding = max(0, (size - span - max(map(len, words))) // 2)
    start = min(max(0, pos - padding), len(text) - size)
    return text[start:start + size]


def match_info(hit, terms, size=140):
    n, found, text, pos, span = hit
    snippet = excerpt(text, pos, span, found, max(size, max(map(len, found))))
    return dict(paragraph=n, keywords=[terms[t] for t in terms if t in found],
                text=snippet, truncated=len(snippet) < len(text))


def search_videos(db, keywords, date_from=None, date_to=None, limit=5, video_id=None):
    integer(limit, 1, 10)
    if not isinstance(keywords, list) or not 1 <= len(keywords) <= 8 or any(
        not isinstance(k, str) or not 1 <= len(k.strip()) <= 64 for k in keywords
    ):
        raise ValueError("请提供 1 至 8 个关键词，每个 1 至 64 字符")
    terms = {k.strip().casefold(): k.strip() for k in keywords}
    for value in (date_from, date_to):
        if value is not None and (not isinstance(value, str) or date.fromisoformat(value).isoformat() != value):
            raise ValueError("日期格式应为 YYYY-MM-DD")
    if date_from and date_to and date_from > date_to:
        raise ValueError("起始日期晚于结束日期")
    query = " OR ".join("(" + " AND ".join(grams(t).split()) + ")" for t in terms)
    source = "pairs JOIN passages p ON p.rowid=pairs.rowid"
    condition = "pairs MATCH ?"
    args = [query]
    if video_id is not None:
        if not isinstance(video_id, str) or not video_id.strip():
            raise ValueError("请提供候选中的完整 video_id")
        # Use the (video_id, paragraph) index, including for single-character terms.
        source, condition, args = "passages p", "p.video_id = ?", [video_id]
    elif any(len(t) == 1 for t in terms):
        # Single characters have no bigram. Scan only for these uncommon requests.
        source, condition, args = "passages p", "1", []
    rows = db.execute(f"""SELECT p.video_id, paragraph, text FROM {source}
        JOIN videos v USING(video_id)
        WHERE {condition} AND (? IS NULL OR date>=?) AND (? IS NULL OR date<=?)""",
        (*args, date_from, date_from, date_to, date_to))
    grouped = defaultdict(list)
    frequency = Counter()
    for vid, n, text in rows:
        folded = text.casefold()
        found = [t for t in terms if t in folded]
        if not found:
            continue
        span, pos = closest(folded, found) if len(found)>1 else (0, folded.index(found[0]))
        frequency.update(found)
        grouped[vid].append((n, frozenset(found), text, pos, span))

    if video_id is not None:
        hits = grouped.get(video_id, [])
        if not hits:
            return dict(total=0, results=[], total_paragraphs=0)
        # One exact term is enough inside a known video. Prefer full coverage,
        # then rare terms, nearby occurrences and earlier paragraphs.
        def paragraph_rank(hit):
            n, words, _, _, span = hit
            return (-len(words), sum(frequency[t] for t in words), span, n)

        video = dict(db.execute("SELECT * FROM videos WHERE video_id=?", (video_id,)).fetchone())
        video["matched_keywords"] = [terms[t] for t in terms if frequency[t]]
        video["matches"] = [match_info(h, terms) for h in heapq.nsmallest(limit, hits, key=paragraph_rank)]
        return dict(total=1, results=[video], total_paragraphs=len(hits))

    # Dampen IDF so one unusual term cannot easily swamp a complete match.
    total = db.execute("SELECT count(*) FROM passages").fetchone()[0]
    weights = {t: sqrt(1 + log((total + 1) / (frequency[t] + 1))) for t in terms}

    def weight(words):
        return sum(weights[t] for t in terms if t in words)

    candidates = []
    for vid, hits in grouped.items():
        seen = frozenset().union(*(h[1] for h in hits))
        if len(terms) > 1 and len(seen) < 2:
            continue
        hits.sort(key=lambda h: h[0])
        best, local = (), ()
        previous = None
        for hit in hits:
            n, words, text, pos, span = hit
            # Compare full single paragraphs with discounted two-paragraph windows.
            score = (weight(words), len(words), -span, -n)
            if score > local:
                local, best = score, (hit,)
            if previous and previous[0] + 1 == n:
                union = previous[1] | words
                if len(union) > max(len(previous[1]), len(words)):
                    distance = len(previous[2]) - previous[3] + pos
                    score = (0.85 * weight(union), len(union), -distance, -n)
                    if score > local:
                        local, best = score, (previous, hit)
            previous = hit
        if len(best) == 1 and len(hits) > 1:
            missing = seen - best[0][1]
            best += (max((h for h in hits if h is not best[0]),
                         key=lambda h: (weight(missing & h[1]), weight(h[1]), -h[4])),)
        rank = (*local[:2], weight(seen), local[2], len(hits), vid)
        candidates.append((rank, seen, best))
    results = []
    for rank, seen, best in heapq.nlargest(limit, candidates):
        info = dict(db.execute("SELECT * FROM videos WHERE video_id=?", (rank[-1],)).fetchone())
        info["matched_keywords"] = [k for t,k in terms.items() if t in seen]
        # Shorten only after ranking. Keep both halves of an adjacent match.
        local_coverage = rank[1]
        weak = 2 * local_coverage <= len(terms)
        if weak and len(best) == 2 and abs(best[0][0] - best[1][0]) > 1:
            best = best[:1]
        info["matches"] = [match_info(h, terms, 48 if weak else 140) for i, h in enumerate(best)
                           if not i or not h[1] <= best[0][1]]
        results.append(info)
    return dict(total=len(candidates), results=results)


def get_context(db, video_id, paragraph, before=2, after=2):
    integer(paragraph, 1, 10**7)
    integer(before, 0, 8)
    integer(after, 0, 8)
    if not isinstance(video_id, str):
        raise ValueError("Invalid video_id")
    rows = db.execute("""SELECT paragraph,text FROM passages WHERE video_id=?
                         AND paragraph BETWEEN ? AND ? ORDER BY paragraph""",
                      (video_id, paragraph-before, paragraph+after)).fetchall()
    if not any(row["paragraph"] == paragraph for row in rows):
        raise ValueError("未找到该视频或段落")
    video = db.execute("SELECT * FROM videos WHERE video_id=?", (video_id,)).fetchone()
    return dict(video, paragraphs=list(map(dict, rows)))
