# 未明子视频出处检索 MCP

在本地校对稿里查找视频，返回标题、平台上传日期、原链接、段号和上下文。调用方负责把描述拆成关键词。服务只读本地索引，无需模型密钥。

## 安装和建库

需要 Git 和带 SQLite FTS5 的 Python 3.10+，只使用标准库。下文的 `python` 可替换为 `python3` 或 Windows 的 `py -3`。首次使用请在终端运行

~~~sh
git clone https://github.com/chosenecho/weimingzi_archive.git
cd weimingzi_archive
python -B video_search/install.py
~~~

已有仓库只需在根目录运行最后一行。程序从 [GitHub 润色基线](https://github.com/chosenecho/weimingzi_archive/releases/tag/polished-base-2017.12.14-2026.11.26)下载约 25 MB 的三个附件，核对压缩包和每份正文的 SHA-256，在临时目录建库。完成后自动清理下载和解包文件。现有 `data/` 不受影响。

该基线有 1,797 篇稿件，拆分后应显示 `Videos, paragraphs: (2088, 107644)`。运行时只需要检索代码和本地生成的 `.state/video-search/search.db`，无需音视频、模型密钥或上游项目。索引包含全文，请勿上传索引、下载包或解压资料。

### 离线安装或更新

无法直接访问 GitHub 时，在另一台机器从上面的润色基线下载下列原始附件，放入同一个目录，保持文件名不变。

- `polished-meta-db.tar.gz`
- `polished-bili_23191782-md.tar.gz`
- `polished-yt_wujixuanshi-md.tar.gz`

在仓库根目录运行 `python -B video_search/install.py --assets "附件目录路径"`，无需自行解压。如果已经完整还原 `data/db/polished.db` 和 `data/polished/`，也可直接执行 `python -B video_search/build_index.py`。

更新时先关闭客户端启动的检索服务，更新仓库后重跑安装命令，再重新连接。安装脚本使用固定的基线标签和校验值。若出现 `SHA-256 mismatch`，请核对下载的版本和附件完整性。若出现 `no such module: fts5`，请更换带 FTS5 的 Python 解释器。建库失败会保留原索引。

公开基线将多分集视频合写在一篇 Markdown 中。建库时按数据库的 `part_count` 核对 `## P01`、`## P02` 等分集标题，缺号、重号、乱序或空分集都会中止建库。单集视频和 YouTube 稿件沿用原 ID。

多分集结果包含整数 `part`、分集标题和带 `?p=N` 的链接。例如《一分钟哲学课》的第二集返回 `BV1cb411U7Gr_p2`、`part=2` 和 [P02 场域](https://www.bilibili.com/video/BV1cb411U7Gr?p=2)。段号从每一 P 的正文重新计数。查询上下文时传完整的分集 ID，结果只覆盖这一 P。

## 连接 MCP 客户端

在仓库根目录执行以下命令获取解释器和服务脚本的绝对路径。

~~~sh
python -c "import sys,pathlib; print(sys.executable); print(pathlib.Path('video_search/server.py').resolve())"
~~~

在支持 stdio 和 `mcpServers` 配置的客户端中加入以下条目。用上面两行输出替换 `command` 和 `args` 中的脚本路径。Windows 路径在 JSON 中可以写成正斜杠。

~~~json
{
  "mcpServers": {
    "weimingzi-search": {
      "command": "python",
      "args": ["-B", "C:/path/to/weimingzi_archive/video_search/server.py"]
    }
  }
}
~~~

保存后重新连接客户端，确认能看到 `search_videos` 和 `get_context` 两个工具。客户端负责启动服务进程。直接启动脚本时会等待标准输入，无需配置端口。工具返回的摘录会进入调用方的模型上下文。

## 第一次查询

可以直接问客户端「请用视频检索查‘哲学思考首先要掌握’出自哪一期，核对上下文，给出具体分 P 和链接」。

也可以先调用 `search_videos`，传入以下参数。

~~~json
{"keywords":["哲学思考首先要掌握"],"limit":3}
~~~

该基线应返回《一分钟哲学课 P02 场域》。取结果中的 `video_id` 和 `matches[0].paragraph` 调用 `get_context`。

~~~json
{"video_id":"BV1cb411U7Gr_p2","paragraph":1,"before":0,"after":2}
~~~

返回的 `part` 是 2，`url` 指向第 2 P。段落编号只用于定位文本，无法直接换算成播放时间。

## DeepSeek Harness

在已配置模型的 Windows 环境中，从仓库根目录运行

~~~powershell
pwsh -NoProfile -File video_search/harness.ps1 "他说小孩照镜子，以为里面那个完整的人就是自己，哪期讲的？"
~~~

脚本为这一次 dsh headless 调用生成并加载 .state/video-search/weimingzi-mcp.patch.yml，不修改现有配置。工具名为 mcp__weimingzi__search_videos 和 mcp__weimingzi__get_context。模型会接收工具返回的原文片段，按现有模型服务计费。默认保留原配置中的其他工具。需要限制信息来源时请用独立配置关闭网页、文件和命令行工具。

## 检索用法

1. 从用户描述提取几个具体词，调用 search_videos。例如 {"keywords":["游戏","玩家","角色","主体"],"limit":5}。支持 1 至 8 个词，每词 1 至 64 字符。每个词按连续原文匹配，空格不会把一项拆成两个关键词。返回的 hint 提醒模型如何核对或停止搜索。可用 date_from 和 date_to 限定上传日期，格式 YYYY-MM-DD，含起止当天。limit 为 1 至 10。
2. 全库单词查询要求原文包含该词，多词查询至少命中两个不同词。相邻双字索引筛选后按原文核实，单字查询扫描正文。按命中自然段数估算词的区分度，罕见词权重更高。每段独立计分，连续两段各有独立线索时，也算一次合并去重后的总分并乘 0.85，取最佳位置。同样的线索集中在同段时优先。排序后，如果最佳单段或相邻两段命中不超过一半的去重关键词，摘录上限从 140 缩到 48 个字符（长关键词允许保留完整词长）。此时仅在相邻段落提供额外线索时附第二处摘录，略去远处的补充摘录。其他候选仍可附第二处互补摘录。truncated 表示该段被截断。keywords 是整段的命中词，可能位于摘录范围之外。
3. 标题相关但摘录没有答到问题时，再调用一次 search_videos。例如 {"video_id":"<上一步返回的完整 ID>","keywords":["镜像","身体"],"limit":3}。仅查该视频或分 P，保留日期筛选，任何一个词命中就返回。优先匹配更多关键词的自然段，再比较词频、间距、段号。limit 在此模式下控制段落数（默认 5，最多 10）。total 仍是命中视频数，total_paragraphs 是截取前匹配的段落数。编号不存在或无匹配时返回空列表，不会扩展到其他视频。
4. 用返回的 video_id 和 paragraph 调用 get_context。正文按空行分段，跳过开头标题，从 1 计数。before 和 after 各默认 2，范围 0 至 8。引用前核实前后文，区分原作者发言、引用和转述。校对稿可能有误，completed_with_failures 表示部分处理失败。
5. 先搜具体场景或动作，再尝试相关人物或专业概念。全库先搜一次。摘录直接命中就用 get_context 核对，跳过视频内检索。主题相符但缺少关键细节时，优先在最相关的一期内换短词搜索，必要时再查第二期。仅当候选都不贴切时换方向再查一次全库。仍无进展就向用户追问一个细节。这是对模型的建议，没有强制限制次数。有多个合理候选就说明差别。证据不足时明确说未确认。保留返回的原链接和分 P，上传日期可能不同于录制日期。段号不能换算为播放时间。

## 验证

在仓库根目录运行 python -B -m unittest discover -s video_search -v。测试使用临时合成数据，覆盖同名和分 P、常见词降权、相邻段落、双字误匹配、日期、单字、上下文边界、校验失败和协议错误。
