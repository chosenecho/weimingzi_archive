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

## 用 AI 找视频出处

只记得一段大意？[未明子视频出处检索 MCP](https://github.com/chosenecho/weimingzi-mcp) 可以从校对稿中查找原视频链接、分集、上传日期和上下文。

**一句话配置**　复制下面这句话，发给你正在用的 AI。

```text
请帮我在当前客户端添加未明子视频出处检索 MCP（名称 weimingzi-search，地址 https://mcp.aivmz.dpdns.org/mcp，使用 Streamable HTTP，无需认证），保留其他配置，添加后帮我确认能否正常检索。
```

如果 AI 没有修改设置的权限，可以在客户端手动添加远程 MCP，选择 **Streamable HTTP**，认证选 **无**，填入以下地址即可免费使用。

```text
https://mcp.aivmz.dpdns.org/mcp
```

> 他好像说过，打游戏想赢就得像上班一样冷静。是哪一期？帮我找链接和原话。

## 非音视频资料

以下基线和增量包不含视频或音频文件。播放量、评论及其他状态反映采集时点。原件未交付的内容不会自动补写。

| 首次收集顺序 | 资料起止日期 | 本批文件数 |
| --- | --- | ---: |
| [非音视频资料基线](https://github.com/chosenecho/weimingzi_archive/releases/tag/archive-base-2017.12.14-2026.12.26) | 2017-12-14 ~ 2026-12-26 | 24,893 |
| [首个周增量](https://github.com/chosenecho/weimingzi_archive/releases/tag/archive-delta-2026.12.28-2027.01.02) | 2026-12-28 ~ 2027-01-02 | 130 |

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
