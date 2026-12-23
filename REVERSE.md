# 从 Antigravity 复制会话到 Codex Desktop

`agy-2-codex` 读取本地 Antigravity 数据，直接在 Codex 数据库的私有副本上追加记录。已有会话保留原样。程序不依赖 codex2codex，不调用官方导入功能。

## 适用范围

- 本机 macOS、Antigravity 2.39、ChatGPT Desktop 内置 Codex CLI 0.177.1，已初始化的 state 64 / history 10、SQLite 桌面设置与本地目录。程序会检查版本和 SQLx 校验值。需要 Python 3.10 以上及 `lsof`。
- 使用原先正向迁移的 `migration_state/manifest.json` 识别旧会话。实际数据库步数、生成记录和父子归属也参与判断。默认保留所有 agy 原件和现有 Codex 会话。
- 跳过归档会话。为保持父子关系完整，如果主会话或其子代理已归档，整组都不导入。报告中的 `skipped_archived_families` 和 `skipped_archived_threads` 分别统计跳过的会话组数和线程数。原件备份中的全局摘要库仍包含归档摘要。
- 支持再次复制全新的会话家族。已经导入后又在 agy 续聊、改写历史或出现无法确认的同 ID 记录时，程序会报冲突并停止。已有目标被删除时保持删除状态。工具不会自动拼接两个平台的续聊。
- 仅涵盖本地会话和项目登记。原工作目录、Git 仓库、账号、插件、授权、自动化和全局模型设置保持原样。远程资源与无法独立解析的继承历史不在当前适配范围内。

## 在另一台 Mac 上使用

Git 只同步工具和文档。`migration_state/` 和 `migration_state_reverse/` 均保留在各自机器上。请在另一台 Mac 原来的仓库目录中执行 `git pull --ff-only`，保留该机上次从 Codex 迁往 agy 时生成的 `migration_state/manifest.json`。工具按这份清单排除旧会话，混用其他机器的清单可能漏掉历史或引发 ID 冲突。

如果重新克隆了仓库，在 `plan` 和 `migrate` 时用 `--manifest` 指向该机原来的清单。例如，将下方路径换成原仓库路径。

```sh
manifest="$HOME/path/to/old-checkout/migration_state/manifest.json"
./agy-2-codex plan --manifest "$manifest"
./agy-2-codex migrate --dry-run --manifest "$manifest"
```

正式写入时保留相同的 `--manifest` 参数。如果该机之前也执行过反向迁移，所有命令还要用 `--state-dir` 指向该机原有的反向账本目录。迁移读取的是运行机器本地的 agy 数据和绝对路径，不会从另一台机器拉取聊天。若包含普通聊天，工具需要通过目标账号已有的普通聊天确认输出目录归属。

## 执行

在本仓库根目录操作。前两条命令只在临时目录处理副本，无需向真实目标发布。

```sh
./agy-2-codex plan
./agy-2-codex migrate --dry-run
```

`plan` 核对清单、项目路径、账号归属、重复记录和冲突。`--dry-run` 进一步转换全部新增历史，用桌面内置程序在临时目录中逐条重建、读取、检查项目列表和恢复未归档主会话。没有提交模型请求或执行历史命令。临时目录不加载原账号登录文件。磁盘使用量与原数据库、附件和历史大小有关，正式写入还需要保留回滚和原件副本。

正式迁移前退出 Antigravity 和 ChatGPT / Codex，关闭占用目标的 CLI、IDE 和后台服务。使用独立终端完成以下操作。工具会用 `lsof` 检查数据库占用，发现活跃进程时停止，并列出 PID。请在迁移完成前保持软件关闭。

```sh
./agy-2-codex migrate
```

输出 `committed` 表示已写入并完成文件校验，请保存 `run_id`。`unchanged` 表示没有新增数据。建议在重开客户端前运行一次独立复核。

```sh
./agy-2-codex verify
```

在桌面打开后检查项目列表、普通聊天、时间顺序、搜索、工具卡片和子代理。离线检查不能保证所有 UI 呈现完全相同，也不能验证真实模型对历史上下文的理解。后续继续聊天会改变文件和时间，`verify` 按发布时的完整快照检查，发现差异会报错。

## 时间与项目归属

- 以 trajectory 的创建时间决定日期目录、文件名和 `session_meta`，以摘要的 `last_modified_time` 决定线程更新时间和文件 mtime，保留源精度。主会话 `recency_at` 取最后一次用户输入时间，子会话取自身创建时间。SQLite 秒和毫秒字段分别按整数换算。保留每条消息的创建和执行时间。原有 rollout 和压缩文件不重写。
- 按真实根目录匹配项目，优先使用桌面已登记的原生项目 ID。原工作目录缺失或已不在该项目的根目录下时，新会话使用当前项目的第一个根目录，历史命令路径不改。即使旧目录仍存在，`working_directory_changes` 也会列出受影响的线程 ID。项目配置缺少创建时间时，以配置文件的可用创建时间、修改时间和最早已知会话时间中的最早值估计。
- 普通对话没有项目 ID。每个主会话使用独立的 `~/Documents/Codex/YYYY-MM-DD/new-chat-<ID前8位>/`，包含 `work/` 与 `outputs/`。子代理共享父会话目录，不单独进入侧边栏。只更新当前桌面账号的输出路径和工作区提示，保留其他账号及原有目录。路径已存在、无法唯一确定账号或使用自定义根目录时停止。
- 普通主会话 `scratch/` 下的普通文件复制到 `work/`，保留相对路径、内容和修改时间，使用仅所有者可读写的权限。计划报告列出文件数和总字节数。子代理若有独立的普通聊天工作文件，工具会停止以免混入父目录。项目会话的工作文件留在原件备份中，不写入 Git 仓库。
- 辅助目录内的符号链接只在账本中保存原路径和链接目标字符串，不跟随或重建。消息直接引用的附件仍须通过真实路径、会话归属和完整性校验。
- 以目标最近使用的 Codex Desktop 配置确定续聊模型和归属。新线程默认只读、按需审批。保留 Gemini 原模型的历史用量记录，原权限和系统消息不会变成新授权或开发者指令。
- 生成原生 JSONL、分页消息、父子关系、名称索引与桌面项目登记。每个保留的步骤都对应历史项，图片及明确引用的本地文件另存并检查 SHA-256。专有工具使用兼容卡片，历史系统输出以被动记录保存。检查点保留原摘要和可核对的输入。原文和其他专有字段还保存在源文件备份中。

## 如何核对已清理的历史

对 Antigravity 已标记为 `CLEARED` 的历史，优先保留用户输入、回复和检查点摘要。工具调用与结果只在有完整配对数据时迁入。缺少参数、结果正文或明确终态时，跳过对应的中间过程，不用转录、渲染卡片或分散的日志拼装工具执行记录。跨清理边界的完整结果仍可用其原始调用 ID、名称和参数配对。普通步骤的完整性检查不变。

演练和发布报告中的 `steps` 是源步骤总数，等于 `mapped_steps`（保留）加 `skipped_cleared`（跳过）。验证时每个源编号只能属于其中一组。跳过的内容不进入 Codex 历史，源数据库和原始文件仍保留在 Antigravity 和正式迁移的备份里。私有账本中的 `cleared_steps` 逐条记录原编号与处理方式。

| 字段 | 含义 |
| --- | --- |
| `cleared_steps`、`cleared_skipped` | `mapping` 中记录已清理步骤总数及其中跳过的数量。已跳过的步骤在账本中标为 `skipped`。 |
| `cleared_checkpoint_summary` | 从唯一的 `<summary>` 区段恢复检查点。原始保留输入清单已缺失时只使用摘要，早期消息仍可在历史中查看。 |
| `artifact_approvals` | 批准整份文档的历史事件。附上文档并保留原始引用，不授予当前操作权限。 |
| `missing_tool_results` | 已取消或报错的规划步骤留下的无结果调用。保留参数并标记执行状态未知，不再次执行。其他未配对调用仍会阻止迁移。 |

## 恢复与回滚

反向迁移账本位于 `migration_state_reverse/ledger.json`，每次发布在 `runs/<run_id>/` 下记录 `before/`、`originals/`、`originals.json`、`journal.json` 和 `report.json`。这些文件含私人聊天、命令和附件，已排除在 Git 之外。请妥善保管整个目录。

需要撤销最近的发布或恢复中断的发布时，在客户端关闭状态下运行下列命令，并将 `RUN_ID` 替换为实际编号。

```sh
./agy-2-codex rollback --run-id RUN_ID
```

回滚会校验写入后的内容和时间。重启客户端、产生新 WAL 或续聊后，如果检测到后续写入，工具会拒绝覆盖。普通聊天工作文件还会核对文件身份和 SHA-256，修改或替换过的文件会阻止回滚。只会清理本次创建且仍为空的目录。遇到中断时请保留账本并等待恢复完成后再打开客户端。

## 自定义路径与测试

各命令接受 `--codex-home`、`--agy-home`（包含 `antigravity` 和 `config` 的目录）以及 `--state-dir`。`plan` 和 `migrate` 可以通过 `--manifest` 指定原正向清单。`migrate` 和 `verify` 可以通过 `--verify-with` 指定匹配的原生程序。使用非 `.codex` 命名的测试目录时，普通聊天目录在该目录下的 `projectless/` 中创建，避免触碰真实 Documents。

```sh
AGY_TEST_CODEX_BINARY=/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex \
  python3 -B -m unittest discover -s tests
```
