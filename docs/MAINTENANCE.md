# 发版与维护流程

运行环境：Python 3.9+ 标准库；发布 Release 需已登录的 `gh` CLI 与仓库写权限。固定白名单创作者：`bili_23191782`、`yt_wujixuanshi`。

## 1. 上游目录约定

- **ASR**：`qwen3-asr-pipeline`（本地默认 `C:\WorkSpace\asr`，ECS 默认 `/opt/qwen3-asr-pipeline`）
- **归档**：`biliyt-archiver`（本地默认 `C:\WorkSpace\bli-youtube` + `D:\bili_yt_dl`，ECS 默认 `/opt/biliyt`）
- **润色**：`pi-polisher-agent`（本地默认 `C:\WorkSpace\project\pi-polisher-agent`，以视频为单位维护 `.data/state.db` 与 `output/<group>/*.md`）

## 2. 初始化已发布指纹（仅首次迁移需要）

将当前已发布链完整还原到独立目录，再生成 `catalog/items_*.jsonl`：

```bash
python scripts/restore.py --preset full --dest ./_published_baseline
python scripts/package_delta.py --bootstrap-from ./_published_baseline
```

如确需把当前上游全量作为增量重新发布，可显式传 `--allow-uninitialized-index`。

## 3. 基线打包与发布

默认输出到 `release_dist/<tag>/`（可用 `--out-dir` 覆盖）：

```bash
# 先本地打包并核对 release_dist/<tag>/metadata/
python scripts/package_asr.py package --tag auto --update-repo-metadata
python scripts/package_archive.py package --tag auto --update-repo-metadata
python scripts/package_polished.py package --tag auto --update-repo-metadata

# 确认无误后直接发布（上传 Release 资产 -> 更新目录/README -> 提交推送 main）
python scripts/package_asr.py publish --tag <tag> --skip-package --clean
python scripts/package_archive.py publish --tag <tag> --skip-package --clean
python scripts/package_polished.py publish --tag <tag> --skip-package --clean
```

## 4. 每周增量更新

`systemd/weimingzi-publish.service` 每周日自动执行增量检测与发布；手动运行或预览：

```bash
# 预览变化（不打包、不修改仓库）
python scripts/package_delta.py --modules all --dry-run

# 仅本地打包 + 离线 restore 冒烟校验
python scripts/package_delta.py --modules asr archive

# 检测、打包、冒烟校验并发布到 GitHub Releases + 推送 main
python scripts/package_delta.py --modules asr archive --publish
```

发布顺序固定为：先校验并上传 GitHub Release 资产，成功后再更新 `catalog/`、`manifests/`、`README.md` 并 `git commit && git push`。

## 5. 回归验证

```bash
python -m compileall -q scripts tests
python -m unittest discover -s tests -v
python scripts/restore.py --preset full --list
```
