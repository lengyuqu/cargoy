# cargoy

[English](README.md) | 简体中文

**面向 AI 编程循环的 Rust 构建工作流 CLI** —— token 高效的诊断压缩、分场景 Cargo 预设、有效配置审计，以及 worktree `target/` 磁盘清理。

> 状态：**早期 MVP（0.4.0）**。当前为 Python 参考实现，单文件、零 pip 依赖。公开接口很小，1.0 之前可能调整。真实仓库基准测试与编译型（Rust）分发已在计划中。

## 为什么需要它

AI Agent 驱动、或在多个 `git worktree` 之间并行开发时，Rust 的「编辑 → `cargo check` → 看报错 → 修复」循环会遇到三个实际问题：

1. **诊断噪音大。** `cargo check --message-format=json` 非常啰嗦；几个级联错误就能吐出几千行、浪费上下文 token。`cargoy check` 对输出流做压缩：精确重复的诊断直接丢弃，只有完全相同的重复级联才折叠，保留根因位置、片段与修复建议，错误未清零前隐藏 warning。
2. **配置冲突不易发现。** `sccache` 拒绝增量编译（`CARGO_INCREMENTAL=1` → exit 101，且不产生任何 compiler-message JSON）；链接器因平台而异（`mold` 仅限 Linux）；Cranelift 需要 nightly；多个 worktree 共享 `CARGO_TARGET_DIR` 会触发 Cargo 文件锁竞争。`cargoy doctor` 按 Cargo 的实际合并顺序（项目 → 祖先目录 → `$CARGO_HOME/config.toml` → 环境变量）解析**生效后**的配置，并给出冲突与修复指引。
3. **worktree 磁盘膨胀。** 每个 worktree 都可能带着数 GB 的 `target/`。`cargoy gc` 找出陈旧的次级 worktree target，跳过符号链接目录，回收空间。

它**不重写** `rustc`、不添加语言特性、不运行构建服务器、也不替代 `sccache`/链接器/Cargo 缓存；只把现有工具按对 Agent 更友好的默认值组合起来。

## 环境要求

- Python **3.11+**（使用标准库 `tomllib`，无第三方依赖）
- `PATH` 中有 `cargo` / `rustc`
- 可选：`git`（worktree 检测与 `gc`）、`sccache`（`multi-worktree` 预设）、`cargo-nextest`（`cargoy nextest`）

已在 macOS（arm64）+ Rust 1.100.1 上验证；CI 在 Ubuntu、macOS、Windows 上运行单测与 CLI 端到端测试。Windows 链接器预设生成尚未在真实 MSVC 工具链上验证。

## 安装

用 [uv](https://docs.astral.sh/uv/) 或 pipx 直接从 Git 安装：

```bash
uv tool install git+https://github.com/lengyuqu/cargoy
# 或：pipx install git+https://github.com/lengyuqu/cargoy
```

或克隆源码做可编辑安装：

```bash
git clone https://github.com/lengyuqu/cargoy.git
cd cargoy
uv tool install --editable .
# 或：pipx install .
```

不借助包管理器也可直接运行脚本：

```bash
python3 cargoy.py --version
```

## 快速开始

```bash
cd <你的 Rust 仓库>
cargoy doctor                              # 只读审计；存在冲突时退出码 1
cargoy init --profile local-fast --write   # 写入 .cargo/config.toml（非 cargoy 生成的配置需 --force）
cargoy setup                               # 可选：把受管规则块写入 AGENTS.md/CLAUDE.md
cargoy check                               # 压缩后的根因诊断
```

## 命令

| 命令 | 用途 |
|---|---|
| `cargoy check [--format ai\|json] [--max-errors N] [--include-warnings] [--timeout S]` | 带压缩诊断的 `cargo check`（流式读取 stdout，超时或 `SIGINT`/`SIGTERM` 时保留已采集的诊断） |
| `cargoy clippy ...` | 带压缩诊断的 `cargo clippy` |
| `cargoy test ...` | 运行 `cargo test`，末尾追加精简的 libtest 摘要（失败项 + `test result:` 行） |
| `cargoy test --no-run` | 仅编译测试 |
| `cargoy nextest ...` | 运行 `cargo nextest run`，复用压缩诊断并输出精简摘要（需安装 `cargo-nextest`） |
| `cargoy doctor [--sizes]` | 自动发现子目录 workspace（如 `src-tauri/Cargo.toml`），审计生效配置、wrapper/incremental 冲突、断链 `target/` 软链、`sccache` 多级缓存健康/命中率、链接器/平台不匹配、工具链问题与 worktree（默认快速跳过递归体积扫描，传 `--sizes` 统计） |
| `cargoy init --profile local-fast --write` | 增量 ON、`[build] rustc-wrapper = ""`（中和继承来的全局 sccache）、平台自适应链接器、`debug = "line-tables-only"` |
| `cargoy init --profile multi-worktree --write` | `rustc-wrapper = "sccache"`（从 PATH 解析）、`CARGO_INCREMENTAL = "0"`、按 worktree 隔离 `target/` |
| `cargoy setup [--dry-run] [--file PATH]` | 在已有的 `AGENTS.md`、`CLAUDE.md`、`.cursorrules`、`.github/copilot-instructions.md` 中创建/追加/更新受管的 `<!-- cargoy:managed:start/end -->` 规则块（都不存在时创建 `AGENTS.md`）；块外用户文本保持不变 |
| `cargoy gc [--apply] [--stale-days N] [--follow-symlinks-under PATH] [--prune]` | 预演/删除根或子目录 workspace 下陈旧的次级 worktree `target/`（以树内最新文件时间判断陈旧；活跃树遇到新文件即短路并把体积显示为 `skipped`；断链标记为 `[BROKEN]` 且永不删除；符号链接 target 默认跳过，传 `--follow-symlinks-under` 可按白名单纳入并保护共享目标；`--apply --prune` 同时执行 `git worktree prune`） |

`init --write` 遇到非 cargoy 生成的 `.cargo/config.toml` 会拒绝覆盖，需显式加 `--force`。备份不会覆盖旧备份：第一份叫 `config.toml.bak`，之后使用带时间戳的文件名。

额外参数会直接转发给 cargo（如 `cargoy clippy --all-targets`）。`test` 子命令会自动把 `--nocapture`、`--test-threads`、`--exact`、`--skip` 等 libtest 参数移到 `--` 之后；也可以显式写成 `cargoy test -- --nocapture`。

### 诊断输出示例

```text
[cargoy] FAIL: 1 root err
1. E0308 src/main.rs:4:21 | mismatched types: expected `String`, found `i32`
   code: let v: String = a::x();
                         ^^^^^^
   note: L4: expected due to this
   fix : try using a conversion method: .to_string() (MaybeIncorrect)
```

- 标题会拼接 primary span 的 label（如 `expected X, found Y`），补齐原始 `mismatched types` 缺失的关键信息。
- 每条诊断保留与 primary span 对齐的 `^^^` 位置标记、多行 span 最多 2 行续行，以及最多 2 条非 primary span label（以 `note:` 呈现）。
- `fix` 保留子提示的上下文说明与 rustc 的适用性标注；超长消息与修复内容会被截断。
- 完全相同的错误（同文件 + 同错误码 + 同消息）会折叠并给出 `@L` 行号提示。位于同一文件、根因（未解析的导入/类型/名字）之后的下游症状（`E0599`/`E0308`/`E0277`/`E0061`）会折叠为 `+N downstream: CODE@Lline`；需要完整清单时加 `--no-cascade-fold`。不同根因绝不合并。
- `--format json` 返回稳定结构：`schema`（`"cargoy.check/1"`）、`ok`（cargo 失败即为 false，即使没有解析到编译诊断）、`cargo_rc`、`stats`（含 `raw_bytes`、`raw_diagnostic_bytes` 等）、`errors`、`warnings`，诊断条目可附带 `caret`/`context`/`related`/`downstream`，必要时附带可选的 `timed_out` / `interrupted` / `stderr_tail` / `test_output`。标题栏压缩统计改用仅诊断字节（`raw_diagnostic_bytes`）。
- 即使已解析到编译诊断，cargo 层面的 stderr 错误（如 build script 失败）仍以 `[cargo stderr]` 呈现；去重键同时包含行号与列号。
- 退出码：成功为 `0`；失败时为 cargo 的退出码（通常 `101`）或 `1`。

### 压缩效果

可用 `python3 bench/bench_compression.py` 复现（对含预置错误的临时 crate 运行真实 `cargo`，隔离 `CARGO_HOME`）：

| 场景 | cargo 原始 JSON | 诊断 JSON | `cargoy` AI 输出 | 降幅 | `cargoy` JSON |
|---|---:|---:|---:|---:|---:|
| 2 处镜像 `E0308` | 6553 B | 6506 B | 290 B | -95.5% | 520 B |
| 3 处不同 `E0308` | 5971 B | 5924 B | 425 B | -92.8% | 703 B |
| 干净 crate | 895 B | 0 B | 23 B | n/a | 200 B |

同一基准下，作者机器上热缓存单次调用的额外开销约 **+75 ms**（主要来自 Python 解释器启动），这也是编译型分发仍在路线图上的主要原因。真实仓库基准测试框架（单仓 + 多 worktree）仍在计划中。

## 已知局限

- MVP 为 Python 参考实现，要求 Python 3.11+；`bench/` 中热缓存额外开销约 75 ms/次（主要是解释器启动）。
- 压缩与级联折叠采用启发式规则并刻意保守；更重视完整性而非简洁时可加 `--no-cascade-fold`。
- `doctor` 使用 `tomllib` 解析 Cargo 配置链；Python < 3.11 时配置审计会静默降级。
- 暂无 MCP 服务与 watch 模式。
- CI 在 Ubuntu/macOS/Windows 上跑 CLI 端到端测试；Windows 链接器预设生成尚未在真实 MSVC 工具链上验证。
- 构建脚本或 wrapper 失败且没有 `compiler-message` JSON 时，诊断通过 `[cargo stderr]` 呈现而非压缩；已有编译诊断时也会提取 cargo 层面的 `error:` 行作为补充根因。

## Agent 技能

面向 AI Agent 的工作流规则在 [`SKILL.md`](SKILL.md)（`cargoy-rust-build`）中。可将其加入 Agent 的 skills 目录，或在 `AGENTS.md` 中引用。

## 许可证

双许可，任选其一：[MIT](LICENSE-MIT) 或 [Apache-2.0](LICENSE-APACHE)。
