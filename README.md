# codex-2-agy

**从 Antigravity 返回 Codex** 可使用本仓库提供的 [agy-2-codex 反向迁移工具](REVERSE.md)。先运行 `./agy-2-codex plan` 查看增量。以下为原来的正向迁移说明。

无损、严格只读地将 **Codex（Codex App + Codex CLI，`~/.codex/`）** 的项目、历史会话（含 `.jsonl.zst` zstd 压缩日志与内嵌 Base64 截图）、子代理（Subagent）与全文搜索索引迁移到 **Antigravity（`agy`，`~/.gemini/`）**。

## 核心特性

- **严格只读 Codex**：通过 SQLite `?mode=ro&immutable=1` 打开 `state_5.sqlite` / `thread_history_1.sqlite`，在内存中流式解压 `.jsonl.zst`，绝不向 `~/.codex/` 写入或修改任何字节。
- **活体进程安全锁（防自杀）**：向真实 `~/.gemini` 写入、清理或回滚前，自动检测运行中的 Antigravity 桌面端与 `language_server` 进程（支持 macOS / Linux / Windows）；如果 `agy` 正在运行，立即拦截并退出（返回码 `2`）。
- **历史 `mtime` 精确同步 + 可选槽位上限保护**：
  - 本工具写入每个 `.db`（以及 `.pbtxt` 和 `brain/<cid>`）后强制调用 `os.utime()` 同步为该会话在 Codex 里的**真实历史修改时间**，确保历史会话按真实时间排序，且绝不会挤掉较新的原生 agy 会话。
  - Antigravity 2.39+ 已取消历史版本的 500 会话数量限制，因此默认**不限制总会话数**，可将全部 Codex 会话完整迁入；如需手动限流或兼容旧版 Antigravity (< 2.39)，可按需传入 `--max-total N` 或 `--reserve-slots N`。
- **原生独立 Subagent（默认 `--subagent-mode separate`）+ 智能模式升级**：
  - 默认为每个 Codex `thread_spawn` 子代理（含多层嵌套子代理）独立创建原生 `.db`，父会话中的子代理卡片可直接点击展开完整执行过程，且子代理带有 `parent_conversation_id` 不会污染侧边栏。
  - 若此前使用旧版 `--subagent-mode inline` 迁移过，再次运行默认 `separate` 迁移时，工具会**自动识别含子代理的父会话并就地升级覆写**，同步清理旧的 `brain/<父会话id>/subagents/`，而零子代理的已迁会话保持完全不动；覆写时自动保留 AGY 侧的 `last_user_view_time` / `pinned` / `archived` 状态。
  - 如仍希望节省空间或避免独立子代理 `.db`，仍可显式指定 `--subagent-mode inline`（内联折叠并存档至 `brain/<父会话id>/subagents/*.md`）或 `--subagent-mode skip`。
- **项目目录内独立备份与状态管理（不污染 `~/.gemini/antigravity/`）**：
  - 所有迁移备份快照与清单默认保存在**当前项目目录** `./migration_state/` 下（`migration_state/backups/<run_id>` 与 `migration_state/manifest.json`，可通过 `--state-dir` 自定义），绝不在 `~/.gemini/antigravity/` 中写入工具元数据。
  - 内置 `clean-orphans` 子命令，可一键清理无对应 `.db` 的孤儿索引、锁文件，并将旧版遗留在 `~/.gemini/antigravity/` 下的备份迁回 `./migration_state/legacy_backups/`。
- **智能合并已有 agy 项目**：
  - 按规范化目录路径匹配现有 Antigravity 项目（自动忽略 `antigravity-vitals` / `swarm_board` 等 sidecar 项目）。
  - 目录一致的直接复用原有 agy 项目 UUID、名称与权限设置；如 Codex 侧包含额外根目录，自动追加到原项目 `projectResources.resources`。
  - Codex 普通对话（`projectless` 或未归属任何项目）原样映射为 agy 的普通对话（`project_id = "outside-of-project"`）。
- **尽可能无损的数据映射**：
  - **`.jsonl.zst` 双源融合**：结合 `thread_history_1.sqlite` 结构化 item 与 `.jsonl.zst` 原始 rollout，还原过期截图到 `brain/<cid>/.user_uploaded/`，补充 `token_usage_record` 与模型名；缺失 history DB 记录时自动走多轮 rollout 回退解析。
  - **全量工具与 UI 卡片**：支持全部 16 种 Codex item 类型，严格保持 `PLANNER_RESPONSE.tool_calls` ↔ `GENERIC` 顺序配对，支持迁移后继续追问。
  - **Codex 专有指令与思考过程清洗**：自动将 Codex App 专有的 `::code-comment{...}`、`::codex-file-citation{...}` 转换为标准 Markdown 卡片与可点击 `file://` 链接，剥离 `::git-commit` / `::git-stage` 等桌面端按钮占位符；自动将延迟落盘在最终回答后的同轮 `reasoning` 归并回回复上方，并清洗重复思考标题与 `<!-- -->` 分隔符。
  - **大输出不截断 + FTS5 搜索 + Transcript**：超过 32KB 的输出自动落盘至 `brain/<cid>/.system_generated/steps/<idx>/output.txt` 并写入 `full_output_uri`；同步生成 `conversations_fts`（FTS5 全文检索）、`annotations/<cid>.pbtxt` 与 `transcript_full.jsonl` / `transcript.jsonl`。
- **零额外依赖**：仅使用 Python 3.10+ 标准库；解压 `.jsonl.zst` 时按 Python 3.14+ 内置 `compression.zstd` → `zstandard` 包 → 系统 `zstd` CLI 依次自动回退。

## 目录结构

```text
codex-2-agy/
├── codex-2-agy                  # 可直接运行的 CLI 入口
├── pyproject.toml               # 包配置
├── migration_state/             # 运行后自动生成：备份快照 backups/ 与迁移清单 manifest.json
├── codex_2_agy/
│   ├── __main__.py              # 支持 `python3 -m codex_2_agy`
│   ├── protobuf_wire.py         # 零依赖 Protobuf 二进制编解码器
│   ├── agy_proto.py             # Antigravity Protobuf Schema 构造器
│   ├── agy_store.py             # agy 项目 / 会话 DB / mtime 同步 / 元数据保留 / 孤儿清理
│   ├── codex_reader.py          # 严格只读 Codex 读取器（含 .jsonl.zst 流式解压）
│   ├── mapper.py                # 16 种 Codex item + separate/inline Subagent 无损映射器
│   ├── project_merger.py        # 项目合并、9 级归属解析、模式升级检测与可选槽位预算规划器
│   ├── safety.py                # 进程安全锁、原子写、快照备份与回滚
│   ├── verify.py                # SQLite / mtime / Protobuf / 配对 / 媒体 / FTS5 校验器
│   └── cli.py                   # plan / migrate / verify / clean-orphans / rollback / inspect
└── tests/                       # 单元测试与端到端合成集成测试
```

## 快速开始

> **重要提醒**：
> 1. 正式写入、清理或回滚真实 `~/.gemini` 前，**务必先完全退出 Antigravity（macOS 按 `Cmd+Q`）**，再在系统终端（Terminal / iTerm2 / Shell）中运行命令。
> 2. 如果 Codex 正在运行，建议也先退出或静置几秒，确保其 SQLite WAL 已刷盘，以读到最新一轮对话。

进入项目目录：

```bash
cd codex-2-agy
```

### 1. 只读预览会话规模与迁移计划（随时可跑，无需退出 agy）

```bash
python3 -m codex_2_agy plan
```

### 2. 清理历史孤儿索引与旧版残留（请先 `Cmd+Q` 退出 Antigravity）

```bash
python3 -m codex_2_agy clean-orphans --dry-run   # 先预览
python3 -m codex_2_agy clean-orphans             # 执行清理并将旧备份移回 ./migration_state/
```

### 3. 执行安全迁移（默认原生 `separate` Subagent + 全量迁入 + 自动识别 `inline → separate` 升级）

请先 `Cmd+Q` 退出 Antigravity：

```bash
python3 -m codex_2_agy migrate --update-existing
# 如需手动限制总 .db 上限（可选）：
python3 -m codex_2_agy migrate --max-total 1000
```

迁移完成后工具会自动运行完整性校验（含历史 `mtime`、SQLite、Protobuf、工具配对与媒体校验），并打印保存在 `./migration_state/backups/<run_id>` 的快照目录与一键回滚命令。

### 4. 一键回滚

先 `Cmd+Q` 退出 Antigravity，再运行迁移输出中给出的回滚命令：

```bash
python3 -m codex_2_agy rollback --backup-dir ./migration_state/backups/<run_id>
```

## 常用参数

| 命令 / 参数 | 说明 |
| --- | --- |
| `plan [-v]` | 只读预览会话规模、项目合并、模式升级与按时间倒序入选的会话 |
| `migrate --dry-run` | 全流程演练，不写入任何文件 |
| `plan / migrate --max-total N` | 可选：手动指定迁移后总 `.db` 上限（默认无限制） |
| `plan / migrate --reserve-slots N` | 可选（旧版 Antigravity < 2.39 兼容）：按旧版 500 上限预留 N 个槽位 |
| `migrate --subagent-mode separate\|inline\|skip` | Subagent 策略（默认 `separate` 原生独立 `.db`） |
| `migrate --state-dir <dir>` | 自定义备份与清单存放目录（默认 `./migration_state`） |
| `migrate --agy-home /tmp/test-agy` | 迁移到独立测试目录（无需退出 agy） |
| `migrate --only <uuid> [...]` | 仅迁移指定 Codex 线程 |
| `migrate --project "<项目名>"` | 仅迁移单个项目（支持 `standalone` 表示普通对话） |
| `migrate --limit N` | 仅迁移最近 `N` 条顶层会话（按更新时间倒序） |
| `migrate --update-existing` | 增量同步在 Codex 端有新改动的已迁会话 |
| `clean-orphans [--dry-run]` | 清理无对应 `.db` 的孤儿索引/锁文件并迁移旧版残留备份 |
| `verify [--only <uuid>] [--max-total N]` | 独立校验历史 `mtime`、SQLite、Protobuf、工具配对、FTS5 与媒体 |
| `inspect <uuid>` | 查看单条 Codex 线程的解析详情 |

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```

## 兼容性与免责声明

- 本工具基于对当前 Codex（`~/.codex/`）与 Antigravity（`~/.gemini/`）本地 SQLite / Protobuf 存储结构的逆向适配，与 OpenAI 或 Google 无官方关联。
- 客户端升级后内部 Schema 或会话上限策略可能发生变化。首次迁移或客户端大版本升级后，建议先使用 `plan -v` 和 `--agy-home /tmp/test-agy` 演练，并妥善保留 `./migration_state/backups/` 快照以便随时回滚。
