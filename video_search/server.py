"""Minimal synchronous MCP stdio server. One JSON-RPC message per line."""
import inspect
import json
import sqlite3
import sys

from build_index import INDEX, readonly
from search import get_context, search_videos

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
TOOLS = {"search_videos": search_videos, "get_context": get_context}


def number(lo, hi, default):
    return dict(type="integer", minimum=lo, maximum=hi, default=default)


def tool(name, description, required, **properties):
    return dict(name=name, description=description,
                inputSchema=dict(type="object", properties=properties,
                                 required=required, additionalProperties=False))


DATE = dict(type="string", format="date")
SCHEMAS = [
    tool("search_videos",
         "从用户模糊描述查未明子视频出处。先用2至4个不同线索的短词查全库，多词至少命中两个。"
         "只找到相关视频时，保留其video_id换短词搜该稿。只有没有可信候选才保留关键线索换书面表达再搜全库。"
         "全库建议最多两次，含并行。仍不确定就说明未确认并追问一个细节。",
         ["keywords"], keywords=dict(type="array", description="每项是原文中连续出现的独立短词，空格不是分词符。", minItems=1, maxItems=8,
                                     items=dict(type="string", minLength=1, maxLength=64)),
         video_id=dict(type="string", minLength=1, description="可选。原样传入含分P的候选ID，仅搜该稿，任一词即可命中，limit控制段落数。"),
         date_from=DATE, date_to=DATE, limit=number(1, 10, 5)),
    tool("get_context", "摘录已对上关键情节时直接展开该段。只知主题相符时优先用search_videos传video_id定位，避免逐篇展开。核对具体情节再给标题、日期、链接和段号。区分相似观点与确切出处，证据足够就停止检索。勿编造时间戳。completed_with_failures 表示处理有失败。",
         ["video_id", "paragraph"], video_id=dict(type="string"),
         paragraph=dict(type="integer", minimum=1), before=number(0, 8, 2), after=number(0, 8, 2)),
]


def search_hint(keywords, total, video_id=None):
    if video_id is not None:
        return "选最贴合的一段用get_context核对，证据足够就作答。" if total else "本期无匹配。另有可信候选可换一篇，否则说明未确认并追问。"
    if any(" " in k.strip() and any("\u4e00" <= ch <= "\u9fff" for ch in k) for k in keywords):
        return "含空格的词按整串匹配。若要组合多个中文词，请拆成数组中的独立项。"
    if not total:
        return "无候选。可改用一个辨识度高的短词。连续两次无进展就停止并追问。"
    return ("先选标题或内容最贴切的一期。若摘录直接回答问题，跳过二次检索，用get_context核对上下文。"
            "否则若主题可信但缺关键细节，优先调用带video_id的search_videos，换一组短词搜该视频内部，再核对。"
            "两次全库搜索都无可信候选就停止并追问。")


def handle(db, req):
    if not isinstance(req, dict) or req.get("jsonrpc") != "2.0" or not isinstance(req.get("method"), str):
        return dict(jsonrpc="2.0", id=None, error=dict(code=-32600, message="Invalid Request"))
    if "id" not in req:
        return None
    reply = dict(jsonrpc="2.0", id=req["id"])
    method, params = req["method"], req.get("params", {})
    try:
        if not isinstance(params, dict):
            raise ValueError()
        if method == "initialize":
            version = params["protocolVersion"]
            result = dict(protocolVersion=version if version in VERSIONS else VERSIONS[0],
                          capabilities={"tools": {}}, serverInfo=dict(name="weimingzi-search", version="0.1.0"))
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = dict(tools=SCHEMAS)
        elif method == "tools/call":
            fn = TOOLS[params["name"]]
            args = params.get("arguments", {})
            inspect.signature(fn).bind(db, **args)
            try:
                data = fn(db, **args)
                if fn is search_videos:
                    hint = search_hint(args["keywords"], data["total"], args.get("video_id"))
                    data = {"hint": hint, **data}
                result = dict(content=[dict(type="text", text=json.dumps(data, ensure_ascii=False, separators=(",", ":")))])
            except ValueError as exc:
                result = dict(isError=True, content=[dict(type="text", text=str(exc))])
        else:
            return dict(reply, error=dict(code=-32601, message="Method not found"))
        return dict(reply, result=result)
    except (KeyError, TypeError, ValueError):
        return dict(reply, error=dict(code=-32602, message="Invalid params"))
    except sqlite3.Error:
        return dict(reply, error=dict(code=-32603, message="Index read failed"))


if __name__ == "__main__":
    if not INDEX.is_file():
        sys.exit("Run video_search/build_index.py first")
    db = readonly(INDEX)
    db.row_factory = sqlite3.Row
    for line in sys.stdin.buffer:
        try:
            reply = handle(db, json.loads(line))
        except (ValueError, RecursionError):
            reply = dict(jsonrpc="2.0", id=None, error=dict(code=-32700, message="Parse error"))
        if reply is not None:
            print(json.dumps(reply), flush=True)
