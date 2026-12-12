# 历史缺陷与可执行性质

审计基线为 `5d927cd`。当前追溯到 35 个提交和 4 个合并 PR。对 `tests/` 的历史增行按测试方法名去重得到 175 个名字，其中包含已删除、重命名、重复覆盖和不再适用的场景。它们用于查找线索，不能作为缺陷数。下表仍在核对，暂不计算覆盖率。

## 有修复前反例的条目

运行 `python benchmarks/regressions.py`。脚本从本地 Git 读取指定提交或其父版本的函数体，在当前依赖和临时目录中替换目标函数，必要时一起加载同版本的辅助函数。先验证预期失败类型，再恢复当前函数运行同一个测试。对于有明确修复提交的 16 组函数反例，还会把同一输入交给原修复函数。包含发布配置 1 组和通用回放表中的 15 组。此方法验证函数级回归，不代表已运行整套历史版本。

| 来源 | 最小触发条件和性质 | 证据 |
| --- | --- | --- |
| `5d927cd` 与重建逻辑调整前的工作区 | ASR 全量库保留未完成、空字幕、缺少文本、标题和时长为空的记录。重建不能套用增量筛选条件 | `test_bootstrap_keeps_every_published_asr_row` 打包并还原含一个正常对照的五条记录。基准函数只重建两条，上一版在比对指纹时拒绝整个索引。当前五条逐字段匹配，已还原内容保持原样。再分别写入跨创作者路径和本组额外文件，两种情况均拒绝初始化 |
| `5d927cd` | ASR、Archive 各有两个视频，只更新其中一个。删除本地索引后重建，未变化视频和评论应保留原标签 | `test_bootstrap_preserves_asr_and_archive_provenance` 用完整离线还原与已提升索引对照。基准函数和修改前工作区把所有记录标为链头。另检查两条流的基线清单、变更表、还原文件单字节修改、旧版基线与新版增量组合、Windows 检出换行及额外字符。校验失败时两份索引均未写入 |
| `6cf37cd` | 正文中连续两个反斜杠后再有一个反斜杠，不能仅凭分隔符认定是网络共享路径 | `test_prose_backslashes_distinct_from_network_paths` 组合中文、英文和数字前缀及两种词，另验证三个实际共享路径被拒绝。旧正则误拒正文，原修复和现行版通过 |
| `6cf37cd` | 示例网址中中文主机说明可以带中文端口占位符。单标签内网主机和内部域名仍要拒绝 | `test_url_placeholders_distinct_from_internal_hosts` 组合两种协议、两个中文主机、两种端口和三个内网对照。父版本误拒示例，原修复和现行版通过 |
| `6cf37cd` | JSON 字段的正文含一个反斜杠、字母 a 和换行符。编码后的转义序列不能作为原始路径再次判断 | `test_sql_json_escapes_do_not_create_network_paths` 组合两个词与换行、制表、回车，核对列表中的原文和敏感字段清理。仅替换 SQL 清洗函数即可复现父版本误拒，原修复和现行版通过 |
| `5d927cd` | 协议大小写、末尾点、子域或异常端口不应让本地网址进入公开字段 | `test_private_url_spelling_does_not_change_export_decision` 以三种协议拼写、六种主机和三种端口生成嵌套值。基准检查函数及其同版正则和主机判断漏过 48/54，现行版拒绝全部，并允许 9 个公开对照 |
| `5d927cd` 和修复前工作区 | 同一创作者的不同视频分别读取 `0/Part.1.txt` 和 `1/part.1.txt`，或把后者换成 `1/part.1.md`。转换后的完整 Markdown 路径按小写比较必须唯一 | `test_polished_paths_unique_after_extension_and_case_normalization` 覆盖两种后缀、全量、串行增量、并行增量，并对不同创作者验证两个正文分别保留。历史函数漏检。另将完整基线脚本与修复前副本分别放入独立进程，Windows 上两版两种后缀都读回两份第二篇正文，现行版拒绝。见本地 `.state/r92alias.log` |
| `f7ef95d^` 中的 `test_v1_multiple_baseline_roots_cannot_prove_current_database_owner`、`5d927cd` | 还原新基线后，旧链的记录仍存在。不能将旧链下一份增量写入新主库 | `test_ambiguous_baselines_cannot_authorize_delta` 混合原链和另一份实际还原的基线记录，组合 v1、v2 状态编号和两种基线标签格式。基准及修改前工作区均漏检 4 例。现行版拒绝写入，数据库和状态字节不变，显式重放后只保留一条链。此处使用当前字段布局，未复原旧版自动备份迁移机制 |
| `5d927cd` | 直接父版本看似有效，但较早祖先范围不足、缺失、错误引用或摘要格式非法 | `test_delta_requires_complete_ancestor_chain_and_scope` 在三份已还原记录中改变一处，再请求第四份。基准漏检 10 例，修改前工作区漏检 9 例并对字符串序号抛出 TypeError。现行版均以 ValueError 拒绝，正常记录仍可应用。见本地 `.state/r90focused.log`。检查历史摘要格式不会重新下载历史清单或认证本地状态 |
| `f7ef95d^` 的 `test_restore_integrity.py`、`5d927cd` | 基线独有的文件在首个增量完成后消失或变成外部文件的硬链接。下一个完整增量必须在数据库与状态变更前失败 | `test_missing_ancestor_payload_blocks_only_matching_scope` 对三流逐一构造上述两种情况，基准函数与修改前工作区均漏检 6 例，现行版拒绝，且仅数据库还原仍成功。见本地 `.state/r89base.log` 和 `.state/r89before.log`。另用 `test_ancestor_inventory_respects_group_and_same_path_updates` 和 `test_superseded_shared_transcript_leaves_ancestor_inventory_after_last_reference` 验证其他组、重复路径与共享转录被合法清理的情形 |
| `5d927cd` 与修改前工作区 | ASR 的六个诊断字段最终都写为 NULL。任一字段含无效 UTF-8 文本时，导出仍应保留公开列和原表结构 | `test_asr_private_diagnostics_are_never_decoded` 使用两组来源逐列插入 `CAST(x'ff' AS TEXT)`，基准和修改前工作区各发生 12 次 SQLite 解码失败。现行版全部通过。另用 `test_asr_delta_reads_only_published_fields_and_preserves_last_valid_export` 验证增量写库使用打包器给出的五个路径，修改前的工作区因读取将被覆盖的源字段而失败。公开标题损坏时现行版拒绝写入，保留上一次有效数据库。见本地 `.state/r88cases.log`，增量反例归入同一组 |
| `5d927cd` 和本次修复前工作区 | 本地校验后替换压缩包、变更表、清单或校验表，远端返回原摘要、新摘要或不返回摘要。即使远端与修改后的暂存文件一致，也必须拒绝确认 | `test_remote_confirmation_uses_verified_digests` 在模拟创建 Release 的回调中追加一个空格。正式发布和草稿各 12 例。基准发布函数漏检 24 例，修复前工作区漏检 16 例，现行版全部拒绝且没有提升元数据，见本地 `.state/r86cases.log`。远端无摘要时只能发现本地变化，无法核实远端文件字节 |
| `6d902b1` | 同一带点名称分别以 .TXT、.srt 和 .vtt 结尾。生成 Markdown 时仅去除文本扩展名，保留其他后缀 | `test_dotted_outputs_replace_only_transcript_extension` 使用两个来源组和两种名称，包括最短样例 a.b。以兼容视图将同一批合成记录交给旧版文档读取器和现行视频读取器。父版本 4 次报告路径重复，原修复版和现行版均保留三份内容，打包路径、数据库路径和输出摘要一致。此处验证命名规则，未重建原始 ASR 数据 |
| `6d902b1` | 只更新第二分 P，让两个分 P 从共享一个文本路径变为各自独立，或反向合并。共享路径清单应反映合并后的完整状态 | `test_asr_delta_recomputes_shared_paths_in_both_directions` 覆盖两个来源组和两个方向，回放时加载同版本的统计函数。父版本 4 次保留旧共享清单，原修复版和现行版均正确。另核对共享时为 1 个文件、7 字节，独立时为 2 个文件、20 字节。去重字节数是附加检查 |
| `5d927cd` | 同名压缩包在摘要校验与读取成员之间被替换。还原应继续使用校验时打开的文件 | `test_restore_uses_verified_archive_when_path_changes` 用 ASR 基线和两个增量，仅在校验后重新按路径打开文本包时切换到另一份合法压缩包，模拟路径替换。旧实现把 `original` 还原为 `edited`，修改前工作区也触发同一断言，见本地 `.state/r81before.log`。现行实现从同一文件句柄完成摘要、成员检查和解包。基线及首条增量按独立模型核对文件和 SQL，第二条增量校验失败后仍保留上一步结果。检查打开的解包输入均已关闭。这项性质不保证同一文件被原地覆写时仍能读到旧字节 |
| `5d927cd` | 润色库包含两条记录，重算摘要后的变更表为空、漏掉一条或重复一条。合并后的公开行与声明必须一一对应 | `test_polished_smoke_requires_exact_change_set` 分别修改变更表、清单和校验表。原函数三次均未拒绝，当前三次拒绝，反序排列两条正确记录仍通过。历史函数的离线解包调用当前还原 CLI，原有逐行比对逻辑来自基线 |
| 本轮修改前的工作区 | 清单摘要与变更表匹配，但表中有一条标题错误。解包期间改写清单的模块名，或把变更表换回正确标题。合并校验仍须发现最初的错误 | `test_staged_merge_uses_verified_control_snapshot` 在解包入口注入两种替换。旧工作区 `.state/r78before` 两次均未报错。现行实现在还原锁内使用同一次摘要检查后的清单和变更记录，两次均拒绝。该时序反例未计入历史组数 |
| `5d927cd` | 丢失发布索引后，统计文件指向一条增量，清单却声明不同标签、父标签或序号。重建时只能补全缺省字段 | `test_initial_index_preserves_declared_chain` 使用三流历史基线与首个增量，逐一替换上述三个字段。原函数接受 9 个错误样本，当前全部拒绝。原有声明和补全的正确声明均通过，摘要取自读取的实际字节 |
| `5d927cd` | 将空变更表改成一行空对象并更新校验表，但不改变清单摘要。基线元数据提升须在写入前拒绝 | `test_baseline_rejects_unpinned_changes` 覆盖三流。原提升函数接受三次，当前全部拒绝且目标目录未创建。此处仅验证提升入口，完整上传另有独立检查 |
| 本轮修改前的工作区 | 读完实体索引后，在暂存的索引和三份控制文件尾部各追加一个空格。目标字节和清单摘要须保持对应 | `test_baseline_promotes_the_validated_bytes` 在临时目录注入文件替换，三流在本地 `.state/r75before` 副本均失败。当前写入已校验字节，三流通过。未列入 Git 历史反例计数 |
| `5d927cd` | 来源列使用 NOCASE 或 RTRIM 时，大写变体和尾部多一个空格的 ID 仍须拒绝 | `test_restore_requires_exact_creator_regardless_of_collation` 和 `test_public_sql_rejects_creator_aliases` 各含 12 个组合，包含两位创作者和不同列名大小写。基线还原接受别名，导出清理未检查实际行。当前在两处明确使用 BINARY 比较 |
| `5d927cd` | 附表中可读取的来源列由表达式生成，旧版 table_info 未列出该列 | `test_generated_creator_columns_are_checked` 在 SQLite 3.31 及以上检查 STORED、VIRTUAL 两种模式。基线还原漏检，现行还原和导出按查询实际返回的列检查 |
| `5d927cd` | 至少 200 条无关 Release 后才出现同名草稿与已发布的 r2，选标签时应返回 r3 | `test_delta_tags_respect_drafts_beyond_first_two_pages` 对三个流分别模拟 200、201、350 条前置记录。基线忽略旧标签，当前读取全部页面，与草稿查找共用分页方法 |
| `5d927cd` | 列表查询异常时停止选标签，防止使用占用状态未知的标签 | `test_delta_tag_lookup_distinguishes_empty_from_failed` 覆盖命令失败、截断 JSON、错误容器和缺失页面，另验证一个有效空页。基线将失败视为空，当前拒绝。仅使用模拟命令结果 |
| `5d927cd` | 视频评论的载体 ID 和评论 ID 分别为 `(a, b:c)` 与 `(a:b, c)`，拼成相同的 `video:a:b:c`。仅更新一方时，另一方的检索结果仍需保留 | `test_colliding_comment_search_keys_follow_surviving_rows` 对精简表与公开全表分别更新两侧，覆盖相同正文、重复重放、清空、作者和检索结果数量。基线及本轮修改前均漏掉一条检索结果。另用 `test_comment_key_repair_is_atomic_and_group_scoped` 在冲突修复后中断并检查回滚、创作者隔离 |
| `5d927cd` | Archive 基线有两个文件，但只有一个属于被索引的实体。发布一条 ASR 增量应完整保留 Archive 状态 | `test_asr_promotion_preserves_independent_archive` 覆盖两组来源、LF 和 CRLF、重复调用。旧发布函数将文件总数从 2 改成 1。当前保留原统计和 CSV 字节，且只读取 ASR 实体索引 |
| `5d927cd` | 校验表里同一文件的两个不同摘要不能因顺序改变而被接受 | `test_checksum_conflicts_are_order_independent` 与 `test_publish_rejects_conflicting_checksums_before_upload`。旧版还原和发布都只保留最后一个值，当前在两处拒绝。覆盖二进制标记、带空格路径、摘要大小写、空行与 CRLF。相同摘要可重复，两组复现共用一个解析根因 |
| `5d927cd` | 压缩包、变更表、清单和校验表必须使用不同的文件名 | `test_control_names_disjoint_from_payloads` 交叉替换 v1 和 v2 中的载荷名、变更表名与保留名。旧版清单校验接受重名，现行校验拒绝 |
| `5d927cd` | 已还原基线和一个增量后，校验表中 CHANGES 的摘要与清单不符时，拒绝重放基线并保留原有状态和行 | `test_conflicting_changes_sum_preserves_applied_chain` 将校验表中的该摘要换成 64 个零。旧版重放覆盖增量，当前在解包前拒绝。分别测试默认和跳过文件摘要计算两种模式 |
| `70b5389` | 配置为 `https://github.com/fixture/archive.git`，Git 用 `insteadOf` 将其改写到临时裸仓库。合法改写不应阻止发布 | `test_configured_origin_survives_git_rewrites` 组合 HTTPS、两种 SSH 写法和有无 .git 后缀。父版本六例均误报目标不匹配，修复提交与当前版通过。当前版另用 `test_changed_push_rewrite_blocks_pending_commit` 验证续传前改写规则或 pushurl 改变时拒绝推送 |
| `70b5389` | 调度服务不能依赖调用进程继承 HOME | `test_unset_caller_home_uses_service_home` 读取服务文件中的显式 HOME 并重定位到临时目录，验证 Git 能读到隔离的全局配置。父版本缺失声明，修复提交与当前版通过。未启动真实 systemd 或读取环境密钥文件 |
| `5d927cd` | 已有 1 字节，服务端从第 0 字节开始返回 4 字节。收到的字节数恰好凑够总长度也不能替换目标 | `test_invalid_partial_response_never_replaces_destination` 对 3 个偏移和 7 种错误响应测试起止位置、总长、正文长度及缺失字段。旧版接受错误拼接，当前保留原目标和已有前缀 |
| `5d927cd` | 响应交替返回相同的两字节前缀与 HTTP 416，重复下载不能无限重置失败计数 | `test_416_replay_is_not_new_progress` 的失败预算为 2、3、5。旧版越过调用上限，当前在首次进展后按预算终止。`test_recover_stale_prefix_and_capped_ranges` 验证清除过长旧前缀后仍能分段完成 |
| `5d927cd` | 最后一次请求收到 416 时，应保留响应错误 | `test_last_416_preserves_http_error` 仅允许一次请求。旧版抛出断言错误，当前抛出同一个 HTTPError 对象 |
| `7e3e036` | 响应声明 10 字节，第一次仅读到 1 至 9 字节时，保留旧文件并从实际断点续传 | `test_short_first_response_resumes_before_replacement` 枚举全部 9 个截断点，原父版本直接将不完整数据替换到目标，原修复函数与现行版都按正确偏移请求剩余字节，并在完整后替换 |
| `dab6540` | 小块持续进展超过 25 次时仍应完成。服务器忽略 Range 时重新写入，最终字节完全一致 | `test_resume_progress_and_ignored_ranges`，种子 0 至 9。旧函数触发 IncompleteRead，当前通过 |
| `4b80779` | 历史索引含评论而上游缺失载体，不能生成清空操作 | `test_partial_upstream_preserves_unseen_historical_comments`，旧函数返回错误增量，当前返回空。另用 `test_unobserved_carriers_never_become_deletions` 扩展两个创作者、三类载体。`test_frozen_projection_copies_only_required_threads` 在同一次检测中保留 BV2 父项但移除全部评论，同时移除 BV4 父项和评论，确认仅前者声明清空，与完整复制路径核对成包结果 |
| `6d902b1` | 两个分 P 从共享截断路径切换到独立路径后，只删除已无引用的旧文件 | `test_delta_merge_removes_superseded_truncated_files`，旧函数遗留旧文件，当前通过。`test_shared_path_cleanup_after_last_reference` 补充 ASR 和 Polished 三次部分替换与重复还原 |
| `dab6540` | GH_TOKEN 优先，未配置则使用 GITHUB_TOKEN | `test_token_environment_precedence` 使用合成环境变量。旧函数在 GitHub API 请求中缺少 Authorization，当前仅向预期 API 发送合成令牌，见 `test_api_credentials_only_sent_to_github_api` |
| `6cf37cd` | 旧库 pipeline_runs 允许空来源，业务表必须满足白名单 | `test_legacy_nullable_run_creator`。旧函数误拒合法的 pipeline_runs 空来源，当前通过两种合法来源、空值和未知来源的矩阵 |
| `5d927cd` | 三流批次在第二条流创建中断后可续传 | `test_multistream_retry_resumes_partial_release` 验证旧实现遗漏待上传记录，当前实现在多次异常后只生成一个提交 |
| `5d927cd` | 元数据生成中途失败时保留原工作区且尚未创建 Release | `test_callback_failure_leaves_checkout_and_release_untouched` 检查工作区、索引与模拟远端 |
| `5d927cd` | 提交成功后推送失败，重试必须送达原提交 | `test_push_retry_reaches_original_commit` 检查本地裸仓库的 main 与提交数 |
| `5d927cd` | 同一工作区只能有一个发布者 | `test_concurrent_publisher_rejected_before_backend` 覆盖嵌套调用与独立子进程 |
| `5d927cd` | 空基线之后允许首次出现动态或专栏 | `test_first_post_creates_missing_archive_catalog` 两个同日条目按 ID 降序写入，检查表头、日期、总数与重复应用。旧版因缺少可选 CSV 失败。已有发布记录时移除 CSV，当前仍报错 |
| `5d927cd` | 提升元数据时内存中的变更、磁盘文件及清单摘要必须一致 | `test_promotion_rejects_changes_divergence_before_writes` 分别追加内存记录或改写磁盘文件并重算校验和，旧版没有拒绝。现版失败前后仓库文件摘要相同 |
| `5d927cd` | JSONL 索引中的 Unicode 分隔符是字符串内容 | `test_unicode_separators_survive_index_roundtrip` 组合 U+0085、U+2028、U+2029、转义换行与三种行尾。旧函数拆错记录，现版读写完全一致 |
| `5d927cd` | 已校验的 CHANGES 也须按物理行读取 | `test_unicode_separators_survive_verified_changes` 用三个 Unicode 分隔符构造基线与两个增量。旧函数 JSON 解码失败，现版核对每步数据库 |
| `5d927cd` | 离线重建润色索引须使用实际校验的控制文件内容 | `test_polished_baseline_package_promote_restore_and_delta_roundtrip` 在读取基线或增量的变更文件后替换磁盘字节。旧函数再次打开并解析替代内容，现版使用已读数据，重建索引与正常路径一致 |
| `5d927cd` | 共享文件保留到最后一个引用消失 | `test_cleanup_preserves_equivalent_shared_paths` 改变点目录、重复分隔符和反斜杠写法。旧函数第一次合并就删掉共享文件，现版第二次替换最后一个引用后才删除 |
| `5d927cd` | 旧路径不能让 ASR 或润色清理删除数据库及其他流的文件 | `test_cleanup_cannot_remove_database_or_foreign_stream` 在两种数据库中分别替换三类旧路径，旧函数误删，现版保留 |
| `f7ef95d^` 的 `test_restore_merge.py` | 合并中途异常须回滚视频、评论和搜索索引 | `test_archive_merge_rolls_back_at_each_write_stage` 恢复并扩展历史 mid_merge_error 用例，在三个写入阶段分别触发失败，比较完整数据库。属于行为保护，未计入旧版失败数 |
| `5d927cd`、`f7ef95d^` 的 `test_restore_merge.py` | 空评论集合也必须替换旧评论和 FTS | `test_archive_merge_respects_creator_and_exact_thread` 旧函数清空 1 时错误删除 1:child 的搜索结果。覆盖两个平台、含冒号的载体与评论 ID、移除字幕、重复应用及分组范围 |
| `5d927cd` | 还原状态不能接受未知版本 | `test_restore_state_rejects_unknown_schema_before_any_write` 以 0、3、布尔、字符串和空值变异状态版本。原函数均接受，现版拒绝且保留原字节，空 v1 状态可重新还原基线 |
| `5d927cd` | 同标签重放不能更换已记录的清单摘要 | `test_replay_cannot_replace_a_pinned_manifest` 对基线和增量追加空格并同步校验文件，分别开关跳过校验。旧版覆盖，现版保持状态和已还原数据 |
| `5d927cd` | 解析的清单、变更列表必须是通过校验的字节 | `test_restore_parses_the_verified_control_bytes` 在校验结束后替换文件，旧版解析后写入的无效 JSON，当前仍使用校验时的内容和原清单摘要 |
| `5d927cd` | 显式指定部分层不能记录成完整还原 | `test_explicit_tiers_cannot_claim_full_restore` 覆盖四种覆盖参数，旧版错误记录 full，现版允许相同范围的后继增量，同时拒绝扩大范围 |
| `5d927cd` | 重放为窄范围后不能依赖旧的完整状态 | `test_narrow_replay_cannot_expand_descendant_scope` 覆盖 light 到 full、raw 与 media 互换，拒绝前后逐项检查文件、行和状态，仍允许继续还原数据库 |
| `5d927cd` | 外部文件的链接不能用作主数据库 | `test_linked_main_database_cannot_modify_external_file` 以临时硬链接重现旧函数继续合并，当前在写入前拒绝。符号链接另在主机允许创建时运行 |
| `5d927cd` | 最后一个资产的创作者目录错误时不能先写入前面的数据库 | `test_foreign_asset_in_last_archive_cannot_advance_database` 把另一创作者的文件置于 B 站资产，旧函数继续还原。现版拒绝且主库、状态和文件保持不变 |
| `5d927cd` | 禁用标记触发拒绝时，异常消息不能携带被拒绝的正文 | `test_sanitization_errors_do_not_echo_rejected_text` 对每个禁止标记插入前后哨兵，验证旧函数会回显片段。当前从文件或内存检查均拒绝并给出相同位置，不包含哨兵 |
| `5d927cd` 回退演练 | 从已还原的 Archive 重建索引，独立评论文件不可遗漏，载体 ID 前缀相同也不能串用 | `test_bootstrap_includes_standalone_comment_files` 用 BV1、BV12、BV1_p2 和两种文件。基准版本映射为空，当前保留全部字节摘要 |
| `69d56a4`、`5d927cd` | 按标签查询失败时，继续分页查找草稿和资产，同名正式版优先 | `test_draft_lookup_across_pages` 模拟 0、1、3 个前置页，修复前与基准函数都遗漏草稿，原修复函数和当前实现均通过。适配器只将旧 REST 字段 draft 映射为 isDraft，继续由被测函数选择发布版本和读取分页资产。两次复现属于同一行为 |
| `0617cae`、`5d927cd` | 命令成功但远端缺件、未上传完、摘要错误或草稿未转正时，禁止提升索引 | `test_unconfirmed_upload_never_promotes_metadata` 基准函数未阻止提升，当前通过 |
| `5b02e86`、`5d927cd` | 重放中间增量必须撤销后续完成标记 | `test_replay_invalidates_descendant_claims` 用 4 个增量反向选择重放起点，基准保留了已过期的后续记录 |
| `5d927cd` | 数据库解包后中断，不能留下旧的成功证明，完整重试能够恢复 | `test_interrupted_replay_clears_proof_before_first_write` 分别中断基线与第 2 个增量，旧函数仍声称全部完成 |
| `5d927cd` | 最后一个资产损坏，前面的数据库不得提前合并 | `test_preflight_preserves_completed_restore_on_bad_last_asset` 基准多出了尚未通过校验的版本的新增行 |
| `5b02e86`、`5d927cd` | 数据库限定的父版本不能证明完整还原。序号、父标签、基线标签都必须匹配 | `test_wrong_chain_and_narrow_parent_rejected_before_merge` 基准接受过窄的父版本，候选拒绝 4 类非法组合 |
| `5d927cd` | 已有同流还原时，缺失父版本不能覆盖当前文件。重放保留其他流 | `test_unrelated_stream_survives_replay_and_missing_parent` 基准继续释放缺少父版本的增量资产 |
| `5d927cd` | v2 声明的变更清单必须存在 | `test_missing_change_list_cannot_skip_comment_replacement_metadata` 基准忽略缺失文件，当前在释放资产前停止 |
| `5152c91` | 旧版 Polished 仅修改 `source_txt_path`，Markdown 路径和内容不变时仍应发布 | `test_legacy_polished_source_path_corrected_without_moving_markdown` 在检测层注入旧版行，覆盖两个创作者和三种路径。父版本的检测函数漏报，当前通过。未运行旧版整包 |
| `5d927cd`、历史快照测试 | ASR 在摘要计算与复制之间被同长度、同时间戳的内容替换时，不能直接接纳新字节 | `test_asr_rejects_source_change_during_freeze` 向文本和字幕的复制过程注入改写，旧函数继续执行，当前检测到不一致并停止 |
| `5d927cd`、公开导出约束 | Linux 服务目录不能出现在公开文本中，正常 HTTPS 路径仍可通过 | `test_private_opt_paths_rejected_in_public_values` 验证原始字符串、内嵌文本和嵌套容器。旧规则漏检，当前拒绝 |
| `5d927cd`、`5b02e86` 暂存隔离 | 暂存夹混入别的流、未选创作者的 CSV、脚本、README 或别的清单时，提升只能写入当前范围 | `test_promote_only_current_stream_and_declared_group` 遍历三流。旧函数递归覆盖无关文件，当前只选择当前流的目录和已发布控制文件 |
| `5d927cd` | 暂存后同流已有新基线，旧包不得覆盖新链 | `test_stale_baseline_cannot_replace_newer_stream` 复现旧代码接受过期包。对三流检查拒绝时仓库字节不变、其他流前进时可提升、相同包可重试。对应早期测试 `test_stale_same_stream_baseline_is_rejected` |
| `5d927cd` | 同标签摘要冲突必须在写入前拒绝 | `test_conflicting_baseline_pin_preserves_every_repo_file` 仅向清单末尾追加空格。旧函数在拒绝前改动仓库，当前三流逐文件摘要均保持原值 |
| `5d927cd` | 更新资产和校验和文件，不能绕过清单固定的摘要 | `test_asset_replacement_cannot_override_manifest_with_new_sums` 分别替换压缩包和变更清单。旧函数接纳，当前拒绝 |
| `5d927cd`、历史暂存清理 | 发布后不得递归删除未托管目录 | `test_publish_preserves_unmanaged_staging` 模拟三流发布。旧函数删除临时目录内的额外文件，当前保留全部文件 |
| `5d927cd` | 同批最后一条流的父标签、基线或序号错误时不得先提升其他流 | `test_bad_last_delta_leaves_all_streams_untouched` 分别破坏第三条链的三个字段。旧函数已写入前两条流，当前仓库摘要不变 |
| `5d927cd`、公开归档约束 | 媒体和敏感文件不得通过公共归档函数进入压缩包 | `test_excluded_media_and_credentials_rejected_before_writing_tar` 交替改变来源名与归档名，共十种组合。旧公共函数接纳，当前在创建归档前拒绝。部分旧调用方另有过滤 |
| `5d927cd` | 独立还原一个版本也必须取得目标目录写锁 | `test_single_release_requires_exclusive_writer` 在另一写入者持锁时请求还原。旧入口忽略锁，现入口在修改状态前拒绝 |
| `5d927cd` | 远端回退解析时，清单标签必须与所请求的标签一致 | `test_fallback_rejects_wrong_manifest_tag` 对三条流替换清单标签，旧解析器接受，现解析器拒绝 |
| `5d927cd`、仓库 ASR 清单 | 首个无父标签和序号的 v1 增量可接序号为 2 的 v2 校正包 | `test_fallback_restores_historical_asr_backfill_after_v1` 用三种返回顺序模拟远端。旧解析器拒绝混合链，现解析器按父依赖排列。错误父标签、跳号和多个无序增量均拒绝 |
| `5d927cd` 的三处数据库导出入口 | 导出校验失败时，已有目标文件必须逐字节保留，新目标不得出现半成品；重试成功后才替换 | `test_failed_database_export_preserves_previous_snapshot` 变异 Polished 分段数、创作者及标题。`test_invalid_sql_values_do_not_replace_last_good_export` 在 ASR 和 Archive 各注入本地路径与私有 URL。三个旧函数分别复现目标文件改变，现实现拒绝并保留原文件。按同一根因归并 |
| `5d927cd`、`f7ef95d^` 快照测试 | 相同大小、相同修改时间的文件在复制后发生改写，不能交付混合快照 | `test_snapshot_rejects_same_size_and_mtime_mutations` 在 Markdown、图片、仅凭据变化的 JSON 写入后替换源字节。旧实现继续返回，新实现拒绝 |
| `5d927cd`、`f7ef95d^` 快照测试 | 备份和文件暂存之间存在数据库提交时停止 | `test_snapshot_rejects_database_commits` 分别在 WAL 与 DELETE 模式由另一连接写入，旧实现返回过时备份，新实现拒绝，重试读到新行 |
| `5d927cd`、`f7ef95d^` 快照测试 | 在共享锁内复核输入集合和同键路径 | `test_snapshot_observes_file_set_under_lock` 注入增加、删除、改映射和无变化四种情况。旧实现仅发现一次，新实现仅接受稳定集合 |
| `5d927cd`、`f7ef95d^` 快照测试 | 重试不得递归删除先前暂存证据 | `test_interrupted_input_staging_retries_preserving_evidence` 旧实现丢失文件，新实现保留原目录并拒绝复用其他已有目录 |
| `0617cae^` | 上游存在的视频、动态、专栏即使没有评论，也应清除旧评论，缺席载体保留。数据库、文件与 FTS 采用一致的来源优先级 | `test_archive_database_files_fts_same_priority` 分别使用空评论表和缺失评论表。历史函数两种情况均保留了三条过期评论，当前只留未出现的 BV2，并核对 FTS |
| `0617cae^` | YouTube 自动生成的评论 Markdown 可进入 light 包，清单接受 markdown 类型 | `test_youtube_baseline_accepts_generated_markdown_and_v1_kind` 在临时目录打包。旧校验器报 Invalid asset tier/kind，当前核对两条评论内容、变更记录中文件摘要以及移除 v2 字段后的 v1 清单 |
| `5d927cd` 实体指纹 | 大小和摘要对应同一次文件读取 | `test_file_size_and_digest_describe_one_read` 在句柄关闭后替换文件，覆盖空文件、单字节和 64 KiB 分块边界。旧实现取到新文件大小和旧摘要，当前实现的两项均对应已读取的字节 |

## 定向变体验证

`test_comment_cache_distinguishes_raw_json_from_surrogate_ids` 建立含三条评论的临时数据库。仅修改自增 ID 时应继续命中缓存。分别修改首、中、末行的 JSON 对象空格、数组空格和对象键顺序时，规范化内容摘要及 JSON 文件保持不变，Markdown 字节发生变化。索引未更新前连续两次启用缓存均须返回与关闭缓存相同的实体。定向变体 `compare_comment_cache_json` 将缓存输入替换成规范化后的评论内容，三次均漏报更新。此变体验证优化边界，未发现已发布版本存在该错误。


`test_staging_never_nests_inside_another_package` 使用两种外层包状态和四种子路径，检查同目录、父目录、嵌套目录都被拒绝，兄弟目录可用，外层路径集合和文件摘要不变。最小反例为已打包的 `first` 下再打包 `first/child`。修复前八组均未抛出 FileExistsError，见本地 `.state/r80before.log`。定向变体跳过祖先检查，要求重现全部八次失败。`test_staging_rechecks_parent_reserved_during_creation` 在创建子目录时注入父目录打包，要求子任务在写入标记和资产前退出。此时可能留下空目录。

`5152c91` 的父版本依赖已移除的还原状态格式。为隔离这项差异，`benchmarks/regressions.py` 在内存中暂时删除当前函数逐实体回填发布标签的语句。`test_polished_baseline_package_promote_restore_and_delta_roundtrip` 捕获了未变更实体被错误标为最新增量的情况。恢复原函数后通过。

`f7ef95d^` 的 `test_remote_descendant_still_protects_dirty_metadata` 针对旧版事务日志。现行协议的同名测试在修复前遇到非快进拒绝，见本地 `.state/r71before.log`。`compare_remote_descendant` 在内存中令远端包含关系检查始终返回假，要求精确复现推送被拒绝的失败，再恢复真实检查。此变体验证当前协议的恢复能力，不代表现行版本能读取旧事务日志。

评论缓存的来源检查出现过一项重构期间的回归。上游 `comments.target_id` 使用 `NOCASE` 或 `RTRIM` 时，SQL 投影可能复制大小写不同或多一个尾随空格的 ID。后续白名单查询会隐藏这些行。修复前 `test_sql_only_comment_creators_require_binary_identity` 在两个平台的四种缓存组合上均未报错，日志见本地 `.state/r73before.log`。现对临时公开表的所有载体键检查精确来源，再逐载体读取和校验。缓存开启与关闭都必须拒绝别名，不得保存缓存。`compare_comment_creator_filter` 在内存中恢复缓存分支的旧查询，要求恰好四个子测试重现漏检。该项单独归为定向变体，不能当成 Git 基线中另一个独立缺陷。

## 已建立测试或待补的历史线索

| 来源 | 需要保持的性质 | 当前证据与限制 |
| --- | --- | --- |
| [Issue 5](https://github.com/chosenecho/weimingzi_archive/issues/5)、`6d902b1` | 带点标题与多分 P 不相互覆盖，同大小同时间的修改也能检出 | `test_dotted_names_and_same_size_edit` 覆盖指纹路径。上表两组函数回放补充 Markdown 命名和共享路径统计。生成器使用带点标题，`benchmarks/legacy_polished.py` 验证本地已还原的 7 个校正文件与重复合并。未取得原始校正包 |
| [PR 1](https://github.com/chosenecho/weimingzi_archive/pull/1)、`0617cae`、`69d56a4` | 未完成上传不能提升索引，续跑只上传缺失文件 | `test_drafts_resume_without_duplicate_release_or_premature_promotion` 覆盖模拟后端和上传故障，另有分页模拟，未执行真实草稿发布 |
| [PR 2](https://github.com/chosenecho/weimingzi_archive/pull/2)、`a735a4d` | 分组与恢复链合法，数据库失败回滚，清空评论时同步更新 FTS | 原有 restore 测试、`test_chain_mutations_fail_closed`、`test_historical_presets`。`test_comment_sequence_matches_fresh_state` 检查新增、替换、清空和重复应用 |
| [PR 3](https://github.com/chosenecho/weimingzi_archive/pull/3)、`5152c91` | 路径变化应发布，更新部分实体时保留其他实体的版本来源 | `test_polished_metadata_only_and_path_only_edits`，另在 Polished 往返测试删除临时索引后从校验过的还原目录重建，核对各实体来源。来源错误已有定向变体，旧版来源路径变化已有修复前反例 |
| [PR 4](https://github.com/chosenecho/weimingzi_archive/pull/4)、`5b02e86` | 暂存隔离，不完整恢复不能初始化指纹，跨流更新保留其他基线 | `test_bootstrap_rejects_partial_or_unpinned_state` 与隔离 CLI 测试。`test_updating_baseline_twice_preserves_other_streams_and_pins` 验证重复提升与跨流隔离。另用 `test_packagers_refuse_occupied_outputs_before_reading_sources` 和 `test_stage_ownership_failure_reentry_and_cleanup` 覆盖六个入口、重入、打包失败、标签错误、增加文件、同大小同时间戳改写和正常清理。另用 `test_independent_packagers_cannot_replace_uploading_assets` 在模拟上传期间启动独立 Python 进程，验证 ASR 全量和增量打包均拒绝占用目录，全部文件保持原值。跨进程恢复见末节。两个克隆的 Git 分歧已验证，跨克隆同时上传未验证 |
| `f7ef95d` | 精简后仍需保护此前修复过的业务行为 | `test_release_fallback_paginates_and_orders_dependencies` 和 `test_tar_bytes_ignore_clock_and_input_order` 已补回分页、依赖、归档确定性与重名保护。需继续核对删掉的暂存、恢复、快照与发布测试，区分已移除机制和仍需满足的性质 |
| `b826874` | 视频级 Polished v2 支持多分 P，旧产物仍可读取 | 合成 v2 基线与增量通过，已验证 r3、r4 完整包，早期基线仅验证现存还原目录和校正增量 |

## 已删除的暂存测试逐项复核

从 `git show f7ef95d^:tests/test_package_staging.py` 读取八个测试的断言。历史 175 个方法名中，在基准提交 `5d927cd` 仍能找到同名的 14 个。其余 161 个需按行为核对，以下记录已审阅的部分。下面的短名省略共同的 `test_` 前缀。现有实现没有旧版发布事务日志。

| 旧方法 | 保留程度与当前证据 |
| --- | --- |
| `explicit_output_is_empty_locked_and_preserved_on_error` | 重入、非空目录和失败保留已有验证。旧版显式目录始终保留。现版在用户要求清理且打包记录匹配时可删除显式目录 |
| `cleanup_needs_matching_managed_ownership` | `stage_ownership_failure_reentry_and_cleanup` 覆盖错误标签、同大小修改和新增文件。用当前目录标记替代原所有权对象 |
| `all_packagers_reject_existing_products_before_reading_sources` | `packagers_refuse_occupied_outputs_before_reading_sources` 覆盖六个真实打包入口。现行异常类型为 FileExistsError |
| `legacy_journal_resumes_original_flat_directory_and_retains_it` | 无标记的旧目录保留。旧日志续传及生成唯一提交尚无等价证明 |
| `publication_records_and_cleans_only_managed_task_outputs` | 真实 ASR 增量包经模拟发布后正常清理，三流未托管目录验证保留。未恢复日志内所有权字段 |
| `duplicate_pending_tag_lists_conflicts_without_effects` | 旧日志冲突列举未实现。同标签索引摘要冲突有独立反例，不能证明多份待处理日志的行为 |
| `multistream_resume_checks_every_selected_transaction_tag` | 当前验证多流父链预检，未覆盖按标签选择、续跑旧事务的语义 |
| `real_subprocess_packages_do_not_touch_uploading_assets` | 真实子进程验证同目录竞争时拒绝写入。旧版为第二个任务自动分配独立目录并允许完成，现版需选择其他空目录 |

## 已删除的还原锁与版本选择测试

对照 `f7ef95d^` 中的 `tests/test_restore_lock.py` 与 `tests/test_release_resolution.py`。以下按行为归并，不把旧方法数计作独立缺陷数。

| 旧测试涉及的行为 | 当前证据和边界 |
| --- | --- |
| 还原结束、抛出异常或进程退出后释放写锁 | `test_restore_lock_released_on_exception_or_process_exit` 通过子进程正常返回、异常和 os._exit 检查再次获取。Windows 上锁文件仍为零字节。未实测 POSIX |
| 列表操作和写入争用 | `test_list_never_claims_destination_and_writer_locks_before_state` 检查列举不创建目录、持锁时仍能列举，并核对第二个写入进程退出码和目标状态 |
| 最新版多步还原使用同一把锁 | `test_latest_lock_survives_between_versions` 模拟版本选择，使用本地基线和四个增量，每步验证另一进程写入失败且不改变状态 |
| 远端默认分支、校正增量、禁用增量、摘要固定 | `test_remote_index_pins_backfills_and_resets_between_selections` 使用模拟 Contents 响应，检查多次选择之间清除旧摘要 |
| 分页、缺失依赖和非法索引链 | `test_release_fallback_paginates_and_orders_dependencies`、`test_chain_mutations_fail_closed` 和上表的历史 ASR 反例。序号本身不能替代 v2 父标签 |
| v1、v2、未来版本、资产契约和文件名 | `test_repo_manifests_and_release_index_are_valid`、`test_validate_manifest_rejects_bad_schema_and_asset_contract` 覆盖仓库清单和非法输入。新加的 `test_manifest_rejects_bad_asset_contracts_and_names` 对真实 ASR 增量清单分别变异七个资产字段样例及七个清单字段样例。旧测试预期拒绝数据库版本 2，当前契约已支持 2，保留拒绝未来版本的检查 |
| 归档元数据稳定性和重复路径 | `test_deterministic_tar_gz_and_duplicate_rejection` 与 `test_tar_bytes_ignore_clock_and_input_order` 检查时间、顺序扰动和重复项 |
| 索引文件读写、摘要追加与重复提交 | 新增 `test_index_file_roundtrip_and_idempotent_history`，按两种流顺序追加七份仓库清单。逐步独立计算期望摘要、父链和序号，逆序重放及错误序号拒绝后检查文件字节不变 |

历史样本顺序为 `asr-base-2017.12.14-2026.07.17` → `asr-delta-2026.08.02-2026.11.26` → `asr-delta-2021.01.22-2024.09.30`。这里验证仓库内的清单和模拟响应，未下载历史资产。

## 历史导出与快照测试的部分复核

对照 `f7ef95d^:tests/test_export_snapshot.py` 中的原始断言，目前覆盖以下行为。

- `test_asr_delta_matches_real_published_v1_column_shape` 保留旧测试中独立列出的 33 个 v1 列名，为两位许可创作者分别生成旧表，合并两次后检查行数、标题、四个诊断字段和未知列排除。使用合成数据库，未重新下载早期实物。
- `test_snapshot_copies_and_sanitizes_fixed_inputs` 逐项检查旧路径拒绝样例，覆盖五种图片扩展名、脱敏 JSON、来源改写后快照不变以及摘要和字节数。本地一致性元数据恢复为 `verified-observation` 或 `shared-lock`。
- `test_sanitize_database_handles_escaped_backslashes_in_json` 对照普通文本与 JSON 嵌套字段，检查中文反斜线、公开链接、凭据移除、内网 URL、网络共享路径和本地盘符。
- `test_snapshot_lock_covers_backup_file_copy_and_recheck` 检查锁内的调用顺序，`test_buffered_inputs_rechecked_before_return` 在 Archive 增量和 Polished 原稿缓冲路径中注入等长改写。观测结果无法证明跨文件原子性。导出失败保护针对单个目标库，未覆盖多库一起提交或操作系统断电。

## 已移除的持续集成配置

`git log 5d927cd -- .github/workflows/tests.yml` 显示 `a735a4d` 加入工作流，`43bdc08` 将 Python 3.9 的执行环境由 ubuntu-latest 固定为 ubuntu-22.04，`84361ec` 删除工作流。该环境选择问题在当前工作区没有对应执行入口。保留历史线索，不能用本机 Python 3.9 测试通过来证明当年的托管镜像可用。未复现当年的镜像环境，未计入已验证组数。

## 复核方式

- 用 `git log --format= --unified=0 5d927cd -- tests` 查找消失的测试和同名修改，结合对应生产 diff 归并根因。
- 每个新反例至少保留一份小型输入，注明种子、预期失败原因和对应的修复位置。因环境或导入失败而报错的用例不能视为复现成功。
- 生成式测试使用 Python 标准库，远端交互均用模拟响应。所有可写数据库、控制文件和测试产物均放在临时目录。

## 已删除的导出与快照测试复核

核对 `f7ef95d^:tests/test_export_snapshot.py` 后半部分的历史断言。当前测试位于 `tests/test_properties.py`，表内短名省略 `test_`。

| 历史行为 | 当前证据和缺口 |
| --- | --- |
| 公开 HTTPS、中文反斜杠、说明文字中的示例网址与 JSON 嵌套敏感值 | `sanitize_database_handles_escaped_backslashes_in_json` 将原始字符串和 JSON 列放入临时数据库，另核对 UNC、内网地址与 Windows 路径会被拒绝 |
| 输入暂存中断后保留证据 | `interrupted_input_staging_retries_preserving_evidence` 核对旧文件字节和新目录。固定输入的复制与脱敏由 `snapshot_copies_and_sanitizes_fixed_inputs` 验证 |
| ASR 基线暂存 v2、Archive 生成双份评论文件，打包不能提前更新仓库 | `benchmarks/compare.py --replay` 对新旧 CLI 的三流检查正式目录、清单和 README 摘要。逐个核对暂存清单、实体索引及变更文件。Archive 额外核对每个载体的 JSON、Markdown 摘要和合成评论的条数与正文 |
| 暂存后的跨流统计更新 | `staged_stream_does_not_overwrite_new_other_stream_stats` 将旧 ASR 场景扩展至三条流。重复提升两次后，另外两条流的统计、最新标签和增量列表保持不变 |
| 同流版本前进后拒绝旧基线 | `stale_baseline_cannot_replace_newer_stream` 覆盖三流真实暂存和拒绝前后仓库摘要，见上表。缺少上下文的旧暂存包仍有局限 |
| 草稿清理由发布逻辑决定 | `three_baseline_commands_keep_staging_and_publish_separate` 检查三条 CLI 的 `--draft --clean` 参数传递，`drafts_resume_without_duplicate_release_or_premature_promotion` 使用本地模拟后端 |
| 同标签重新打包前恢复旧事务 | 当前实现拒绝占用的暂存目录，未提供旧版事务日志恢复能力。保留为未验证项 |

## 已删除的离线重建拒绝测试

`test_bootstrap_preserves_indexes_on_invalid_completion_or_database` 对 ASR 和 Polished 生成最小数据库及版本 1、2 的还原状态。预先保留一份有内容的索引，按下表逐项改变输入。每个失败都核对错误原因和临时树内所有文件的 SHA-256。两个解释器各通过 16 个组合。

| `f7ef95d^` 中的方法 | 历史触发条件与本轮验证 |
| --- | --- |
| `test_bootstrap_rejects_unindexed_successor` | 已登记基线之外出现同流的额外增量。拒绝重建且保留原文件，扩大到两条流和两种还原状态 |
| `test_bootstrap_rejects_wrong_sqlite_schema_and_creator` | 分别在业务表写入非许可来源或将数据库置空。触发来源或表结构错误，保留已有索引 |
| `test_bootstrap_rejects_v1_and_v2_narrowed_completion_proof` | 只具备一个创作者的 full 记录不能初始化双来源索引。当前验证直接构造两种状态，未重放原例的旧版双层增量迁移操作 |

这是历史断言的部分复核，未把它们作为新增的独立缺陷或修复前失败组数。

## 已删除的还原合并及完整性测试复核

依据 `f7ef95d^` 中的 `tests/test_restore_merge.py` 与 `tests/test_restore_integrity.py`。本轮覆盖状态版本、同标签不可变性、部分还原的后继范围限制、主库链接、资产归属及窄范围重放。另有 `test_replay_checks_linked_text_before_applying_sql` 检查目标文本已有硬链接时不能先写入增量数据库。新状态已支持按来源与层检查多个增量之前记录的文件。旧状态缺失的历史文件清单仍须重放补齐。同一流多个旧基线并存时已验证拒绝继续合并与显式重放。基于缓存资产为旧状态重建可信范围和中断后的旧事务恢复，尚未全部证明。

## 并行路径的行为保护
- `test_early_comment_outputs_match_serial_after_edits_and_clears` 用真实 CLI 生成 385 组评论，包含空载体、带 aid 的父实体和独立评论。跨主进程与工作进程边界编辑、清空后核对两轮串行和并行产物，以及第二轮缓存字节。
- `test_early_comments_never_commit_on_late_source_change` 用线程池替代进程池以控制时序。在第一个分段已生成变更文件时向上游提交修改。断言两个任务全部结束，拒绝发布且不产生缓存或发布目录，索引保持不变。以上两项是并行路径新增的保护，不计入历史反例。


- `test_detection_failure_in_any_stream_prevents_all_staging` 逐流注入无效的来源索引，要求 CLI 失败、指向对应索引、正式目录保持原状且不创建暂存包。
- `test_parallel_packages_match_serial_and_verify_all_streams` 使用同一组本地输入，对照串行与并行的发布清单、资产摘要和数据库内容，检查三次离线还原成功。
- `test_parallel_smoke_failure_blocks_promotion` 等待三个验证任务全部到达，再让 Archive 失败，要求另外两项退出且模拟发布入口没有被调用。

并行模式为新增选项，以上三项不计入历史失败数。

## 基线和增量的评论统计

`test_comment_catalog_matches_independent_threads` 使用两个来源、三种载体、相近 ID、缺失日期和不同的置顶与作者标记，对照 Python 逐行模型验证 SQL 聚合的载体数、评论数和日期。分别检查基线保留最小日期、增量只包含最大日期及无日期的历史默认值。另用 `test_archive_delta_public_columns_and_carriers` 验证最终动态和专栏 CSV、统计、数据库公开列与 FTS 行数。

## 发布恢复的历史断言

对照 `f7ef95d^:tests/test_publish_recovery.py` 和 `f7ef95d^:tests/test_publish_git_recovery.py`。上表三项回放时一并加载旧版 `publish_packages` 与 `commit_and_push`。测试使用真实本地 Git、模拟 GitHub Release。

- `test_callback_does_not_mutate_live_metadata` 和 `test_publication_lock_prevents_concurrent_entrypoints` 分别由生成失败和并发测试覆盖。
- 对于 `test_each_remote_interruption_resumes_without_duplicate_commit`，分上传和 Git 两阶段验证。`test_retry_faults_at_each_git_boundary` 在更新索引、提交和推送边界插入异常，重试后远端只多一个提交。`test_pending_push_rejects_dirty_edit_wrong_scope_or_new_destination` 检查本地编辑、范围不全、远端发布异常及目标改变。
- `test_git_preserves_all_pinned_controls` 逐字节核对 Git 暂存结果。`test_legacy_crlf_controls_rejected_before_upload` 验证旧包触发换行转换时停止。这两项单独验证，未计入历史复现组数。

三流测试连续注入四次中断。第二条流只传完一个文件后创建响应丢失，补传完成后响应丢失，草稿转为公开后响应丢失，最后一条流确认时写盘失败。重试期间另行模拟发布说明被改写、已完成的 Release 消失和部分上传的资产摘要改变。冲突时上传次数不变，正常恢复后九个控制文件各上传一次，裸仓库的 main 只增加一个提交。再次进入发布会话没有额外操作。

以上四次异常在同一进程里注入。另有 `test_process_exit_after_upload_releases_lock_and_resumes` 在独立子进程中写下模拟远端结果，立即调用 `os._exit(73)`，跳过正常清理。父进程重新获得锁，读取磁盘记录，无需重新创建 Release，最终推送一个提交。旧版事务日志、跨克隆同时上传和 Git 命令执行中断电仍未完整覆盖。

## 归档评论文件归属

本次重构中发现，单独记录，不计入基线历史缺陷数量。全量索引曾检查完整路径中的小写 `.comments.`，而增量检查文件名并忽略大小写。目录 `dynamics/a.comments.b/` 下的正文可能被评论渲染覆盖，`x [BV1].COMMENTS.MD` 可能漏掉重写并留在视频实体里。

`test_archive_comment_ownership_uses_only_the_filename` 在两个白名单来源和三类载体上要求正文原样保留、旧评论消失、评论归入正确标识、全量和增量文件摘要映射一致。修改前在视频实体的摘要映射上失败，记录在本地 `.state/r59before-test.log`。对这类历史误归属，重新生成的实体索引可能出现一次变更。既有发布包未重写。


## 旧版发布检查与跨克隆冲突

`benchmarks/regressions.py` 的 `compare_publish_configuration` 分别加载 `70b5389^` 和 `70b5389` 的 `ensure_clean` 以及同版本服务文件。当前版本使用 `ensure_clean_main`。旧的仓库名后缀校验在 `f7ef95d` 删除，当前初次发布仍允许镜像，不能据此证明初始 Git 目标和 GitHub Release 仓库属于同一个项目。续传单独校验仓库参数及 Git 实际推送地址的摘要。

对照 `f7ef95d^:tests/test_publish_git_recovery.py` 的九项测试，所有 Git 操作均使用临时目录和本地文件协议。

| 旧行为 | 当前证据及边界 |
| --- | --- |
| 远端链变化、元数据改名 | `test_competing_clone_preserves_remote_and_pending_metadata` 在本地提交完成、推送中断后，由第二个克隆依次提交 README、修改目录记录、重命名记录。每次续传均因非快进推送而停止，远端提交、本地提交、续传记录与模拟 Release 创建次数保持不变 |
| 提交已成功但响应丢失，随后手动推送 | `test_manual_push_after_interruption_reuses_commit` 再次进入发布后仍只有同一提交和一次模拟发布，续传记录已清理 |
| 远端整合前的未提交编辑、远端已包含本地提交时的编辑 | `test_pending_push_rejects_dirty_edit_wrong_scope_or_new_destination` 验证待推送时保留本地编辑。扩展的 `test_manual_push_after_interruption_reuses_commit` 核对手动推送后工作区和暂存区各有独立编辑时，拒绝恢复并保留编辑、Git 状态、续传记录和远端提交。还原原始字节后完成恢复。另用同名历史测试覆盖远端已有后继提交的情况 |
| 已快进工作区、发布中远端前移、部分应用时快进、合并意图恢复 | `f7ef95d` 移除了自动整合协议。当前遇到分歧停止，保留记录供人工协调。上述四项自动合并性质没有按旧契约恢复，不计入通过数 |

`test_remote_descendant_still_protects_dirty_metadata` 使用两个临时克隆，在本地推送成功但调用方未收到响应后，另一克隆追加两次提交。恢复时有独立编辑则保留原文件与日志，查询或抓取被中断时仍保留日志和各引用。确认原提交为远端祖先后清除记录。检查远端仍为第二次追加的提交，本地 HEAD、所有引用、FETCH_HEAD 和模拟发布次数保持不变。`test_remote_acknowledgement_requires_one_stable_destination_and_tip` 另模拟读写地址不一致、多个地址、错误引用、重复响应、分支消失或再次前移。

旧的 `test_publish_recovery.py` 另有九项。发布顺序、重复恢复、资产变更、远端摘要冲突、锁、回调和中断分别见多流、草稿、并发和 Git 边界测试。其中 `f7ef95d^` 的 `test_committed_metadata_revert_is_preserved` 在本地提交后、推送前中断，再把元数据写回父版本原值。现由 `test_pending_push_rejects_dirty_edit_wrong_scope_or_new_destination` 分别写入独立文本和父版本原值。两种情况均拒绝恢复，文件、本地提交、远端分支和日志字节不变。这是历史断言的恢复，没有新增独立根因计数。

旧版 `test_draft_requires_explicit_resume` 依赖独立事务文件和按标签显式恢复。基线 `5d927cd` 允许同标签非草稿发布直接发布现有草稿。新增 `test_repeated_draft_keeps_stage_until_non_draft_publish` 在模拟后端分别对三个流重复两次草稿操作，再执行非草稿发布。仅创建一次 Release，草稿期间保留暂存文件，直到正式发布才提升元数据。该测试替换了本地包验证入口，未验证旧版按标签恢复协议。

旧测试 `test_package_only_cannot_replace_pending_draft_assets` 要求阻止重复使用同目录、父目录和下级目录。`305500d`、`a735a4d`、`5b02e86` 的 `assert_staging_available` 通过旧版待发布日志判断三种关系。用回放工具的 `historical_function` 提取这三个版本的函数，分别给出 `uploaded` 和 `complete` 两种日志状态以及七种路径。共 42 次比对通过。已上传时拒绝同目录、父目录和四种子路径，允许同级目录。日志标为完成后旧函数允许所有路径。`f7ef95d` 删除该协议。现行暂存层通过目录标记拦截嵌套，覆盖持有标记的已完成包和中断包，不依赖草稿是否已上传。当前实现对仍留有标记的已发布包也拒绝嵌套。缺少标记的旧目录仍没有等价的嵌套保护。

## 合并与发布提交核对

按 `git rev-list --parents 5d927cd` 区分 31 个非合并提交和 4 个合并提交。PR 1、2、3 的合并提交 `0e70d1f`、`b62aec6`、`cd5fd66` 的树与第二父提交完全相同。PR 4 的 `25c9b88` 相对第二父提交 `5b02e86` 只增加第一父提交 `70b5389` 的两个改动，即按 Git 配置读取 origin、服务指定 HOME。这些改动已有函数与服务反例。四个合并不单独增加根因数。

对六个只改变 README、目录和清单的发布提交，用 `git show <提交>:<路径>` 读取当时的对象，逐个比较索引、校验表、清单和变更表。以下行数是变更表的记录数。所有八个包的资产名称和声明摘要在清单与校验表之间一致，未据此推断远端实际字节。

| 提交 | 发布内容 | 控制文件的 SHA-256 |
| --- | --- | --- |
| `4546452` | Polished 初版，2,088 行 | 仅 CRLF 表示匹配 |
| `0e4162e`、`058e57a` | ASR 和 Polished 点号标题回填，各 7 行 | 仅 CRLF 表示匹配 |
| `809093c` | Archive、ASR、Polished 三条基线，9,292、2,088、2,088 行 | Git 原始字节匹配 |
| `c22c6d7` | Polished r3，2,088 行 | 仅 CRLF 表示匹配 |
| `5d927cd` | Polished r4，1,797 行 | Git 原始字节匹配 |

仅 CRLF 匹配指在内存中把 Git 对象的 LF 换成 CRLF 后，清单摘要与索引和校验表一致，变更表摘要与清单和校验表一致。四次发布共用换行转换问题。当前用 `test_git_preserves_all_pinned_controls` 检查三流两种发布方式，`test_legacy_crlf_controls_rejected_before_upload` 检查 Git 会改变控制文件字节时在上传前拒绝。历史对象不改写，实际还原不尝试其他换行形式。

另查 `5d927cd` 中不含变更表的四条旧版清单。Archive 和 ASR 各有一条基线和一条增量，最后一次修改均为 `f73f616`。四条清单均仅 CRLF 表示匹配校验表。连同上表四次发布的八份文件，这解释了 Git 对象中 20 份清单和变更表有 12 份以 CRLF 计算摘要的来源。

## 6cf37cd 的修复范围

对照父提交，两个生产文件共涉及四项行为。上表三项公开文本处理和已有的 `test_legacy_nullable_run_creator` 分别回放各自修改的函数，四项均有父版失败、原修复通过和当前通过的证据。函数回放使用当前其余依赖。旧测试中的组合样例继续由 `test_sanitize_database_handles_escaped_backslashes_in_json` 保留。

该提交另有两份初始化索引。跳过各一行 `_meta` 后，Archive 有 9,292 个唯一实体，ASR 有 2,088 个，来源均属于白名单。两份索引各自统一指向当时的增量链头。旧版清单缺少逐实体变更表，无法仅凭这些标签推断每个实体的实际首次或末次发布。这些记录不增加上述修复项数量。
