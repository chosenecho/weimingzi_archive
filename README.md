# 未明子资料档案库

> [!WARNING]
> **免责声明与二创警告：使用该项目二创，不获得任何人的授权。**
>
> - 本项目只做公开内容的个人资料归档。仓库里的 [MIT 开源协议](archive/LICENSE) **只管脚本和说明文档本身**，不管里面收录的视频、音频、视频文案、字幕、弹幕、图文、图片和评论（具体权利归属见 [`CONTENT-RIGHTS.md`](archive/CONTENT-RIGHTS.md)）。
> - **使用该项目二创，不获得任何人的授权**（包括原作者/权利人、第三方素材权利人、原平台以及本仓库维护者）。如果你想拿这些内容去做剪辑、二创、转载、配音、商用或训练模型，必须自己向对应权利人申请授权，并自行承担一切法律与平台风险。
> - 本项目维护者不对任何二创行为作背书或担保，也不承担任何连带责任。

本库收录未明子在哔哩哔哩和 YouTube 的公开资料。非音视频资料、转写稿和润色稿各自独立发布。

| 资料 | 下载入口 |
| --- | --- |
| 字幕、弹幕、评论、动态、专栏、图片和作品元数据 | [最新非音视频资料增量](https://github.com/chosenecho/weimingzi_archive/releases/latest) · [累计 SQLite 目录](https://github.com/chosenecho/weimingzi_archive/releases/latest/download/catalog.sqlite) · [校验和](https://github.com/chosenecho/weimingzi_archive/releases/latest/download/SHA256SUMS.txt) |
| 机器转写正文和时间轴字幕 | [ASR 转写基线](https://github.com/chosenecho/weimingzi_archive/releases/tag/asr-base-2017.12.14-2026.12.21) |
| Markdown 润色稿 | [润色基线](https://github.com/chosenecho/weimingzi_archive/releases/tag/polished-base-2017.12.14-2026.11.26) |

## 用视频检索 MCP 查出处

记得视频里说过的话，可以用 `search_videos` 查标题、上传日期、分集和原链接，再用 `get_context` 查看命中段落的前后文。检索在本机运行，使用公开润色稿，无需下载音视频。

准备 Git 和带 SQLite FTS5 的 Python 3.10 或更高版本。首次安装运行以下命令，已有仓库可在仓库根目录直接运行第三行。

```sh
git clone https://github.com/chosenecho/weimingzi_archive.git
cd weimingzi_archive
python -B video_search/install.py
```

安装程序从[公开润色基线](https://github.com/chosenecho/weimingzi_archive/releases/tag/polished-base-2017.12.14-2026.11.26)下载并校验约 25 MB 的材料，在本地生成 `.state/video-search/search.db`。仓库只提供程序和说明。索引含正文，请勿提交或上传。

在支持 stdio 的 MCP 客户端中把启动命令设为 `python`，参数依次填 `-B` 和 `video_search/server.py` 的绝对路径。连接后可以问「请用视频检索查‘哲学思考首先要掌握’出自哪一 P，给我原链接和上下文」。预期命中《一分钟哲学课》[P02 场域](https://www.bilibili.com/video/BV1cb411U7Gr?p=2)。

[完整安装、离线建库、客户端配置和调用示例](video_search/README.md)

## 非音视频资料

以下基线和增量包不含视频或音频文件。播放量、评论及其他状态反映采集时点。原件未交付的内容不会自动补写。

| 首次收集顺序 | 资料起止日期 | 本批文件数 |
| --- | --- | ---: |
| [非音视频资料基线](https://github.com/chosenecho/weimingzi_archive/releases/tag/archive-base-2017.12.14-2026.12.26) | 2017-12-14 ~ 2026-12-26 | 24,893 |
| [首批增量](https://github.com/chosenecho/weimingzi_archive/releases/tag/archive-delta-2026.12.28-2026.12.29) | 2026-12-28 ~ 2026-12-29 | 35 |

后续批次见 [Releases](https://github.com/chosenecho/weimingzi_archive/releases)。日期取自作品发表时间，随附主页的采集时间不延长作品日期范围。接续时请按每批的“上一批”链接查找。

## 直接使用

1. 只查目录时，下载并打开 `catalog.sqlite`，在 `inventory` 视图按作品标识、分 P 或文件类型查询。`asset` 给出分包名，`stored_path` 给出包内位置。
2. 需要对应文件时，下载相应 ZIP，解压到存放 `catalog.sqlite` 的目录。保持包内 `馆藏/` 层级。ZIP 互相独立，普通软件即可打开。
3. 首次取回全部非音视频资料时，从基线开始依次解压各批 ZIP，使用最后一批的累计目录。已有前几批时只需补后续 ZIP 和新目录。每批的校验和只适用于该批附件。GitHub 自动附带的源码包不含资料。

例如，查询一件作品第二分 P 的所有资料。

```sql
SELECT role, language, asset, stored_path, sha256
FROM inventory
WHERE platform = 'bilibili' AND code = 'BV1ZA411H7oy' AND part = 'P2'
ORDER BY role, language;
```

该例的字幕、弹幕、元数据和封面都在 [bili-video-docs-002.zip](https://github.com/chosenecho/weimingzi_archive/releases/download/archive-base-2017.12.14-2026.12.26/bili-video-docs-002.zip)。作品文件按标识存放，共用图片和登记表另存于 `bili-shared-images` 系列。

## 维护

[本地程序](archive/README.md) 用 Python 3.10+ 标准库接收、核对和取回文件。上游按批交付，补交一个文件即可单独接收它。本地接收不会触发上传。独立部署的发布服务定期检查已交付的资料，只有实际变化才生成增量。

[目录格式](archive/FORMAT.md) · [维护手册](docs/MAINTENANCE.md) · [本批验收](docs/ACCEPTANCE.md) · [产品需求](docs/PRD.md) · [架构](docs/ARCHITECTURE.md) · [交付计划](docs/PLAN.md)
