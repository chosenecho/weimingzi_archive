# 本地归档程序

使用 Python 3.10 或更高版本，标准库即可。以下命令在本目录运行。`$lib` 是馆藏根，`$src` 是包含平台目录的交付根。

```powershell
$lib = '../library'
$src = '../downloads'
python -B archive.py status $lib
python -B archive.py verify $lib --id BV1ZA411H7oy --part P2 --role subtitle
```

| 命令 | 用途 |
| --- | --- |
| `receive <馆藏根> <交付根>` | 接收完成品。可选 `--only <清单>`、`--link-media`、`--rehash`。 |
| `status <馆藏根>` | 输出文件数、逻辑字节、类别、存放方式、留存及异常数。 |
| `verify <馆藏根>` | 核对 SQLite 与文件摘要。不限范围时还查未登记文件。 |
| `restore <馆藏根> <输出根>` | 按原交付键输出。默认独立复制，可选 `--link-media`。 |

`verify` 和 `restore` 支持组合 `--platform`、`--kind`、`--id`、`--part`、`--role`。例如 `--platform bilibili --kind video --id BV1ZA411H7oy --part P2 --role audio`。参数按目录实际值精确匹配。除 `status` 外均可加 `--progress`。

**空间提醒**　接收和取回在未指定 `--link-media` 时会复制所选全部文件。取回前先选择范围并检查空间。公开资料不包含音视频文件。同卷硬链接共享内容。需要修改文件时请先复制一份。

更多示例见[维护手册](../docs/MAINTENANCE.md)。目录和 SQL 见[格式说明](FORMAT.md)。
