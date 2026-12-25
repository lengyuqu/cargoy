# cargoy

[English](README.md) | 简体中文

**`cargoy`（"cargo why?"）—— 补齐 Cargo 在 AI 编程循环与多 worktree 协作下的能力缺口。**

Cargo 本身非常擅长构建 Rust，而 `cargoy` 专注补上它缺失的那一层：**可解释性**、**安全默认配置** 与 **worktree 磁盘治理**——不替代 Cargo、不重写 `rustc`、也不常驻构建守护进程。

> 状态：**早期 MVP（0.6.1）**。当前为 Python 参考实现，单文件、零 pip 依赖。公开接口很小，1.0 之前可能调整。真实仓库基准测试与编译型（Rust）单二进制分发已在计划中。

## 为什么需要它（`cargo why?`）

1. **为什么报错刷了上千行，却看不到根因？**
   `cargo check --message-format=json` 极易被级联噪音和模板信息淹没上下文。
   → **`cargoy check` / `clippy` / `test` / `nextest`**：丢弃精确重复项，优先输出根因错误（`E0432`/`E0433`/`E0412`…）并附带 span label、对齐 `^^^` 光标与修复建议，保守折叠同文件下游症状，错误清零前隐藏 warning；自动发现子目录 workspace（如 `src-tauri/Cargo.toml`，或用 `--dir` 指定）；支持 `--timeout` 流式保底刷新；`nextest` 默认注入 `--status-level=fail` 并结构化提炼失败摘要。

2. **为什么 `sccache` 直接 exit 101 / 缓存总不命中 / 构建越来越慢？**
   `sccache` 拒绝 `CARGO_INCREMENTAL=1`（exit 101 且没有任何编译器诊断），各平台链接器不同（`mold` 仅限 Linux），版本管理器 shim 每次多花启动开销，未调优的 `[profile.dev]` 会让 `target/` 急剧膨胀。
   → **`cargoy doctor`**：按 Cargo 实际合并顺序（项目 → 祖先目录 → `$CARGO_HOME/config.toml` → 环境变量）审计**生效后**的配置，探活 `sccache` 统计、`SCCACHE_ENDPOINT` TCP 连通性与 L0 本地缓存占用率（`>= 90%` 预警），识别 `mise`/`asdf`/`rtx`/`vfox` shim、开启 `sccache` 时残留的 `target/debug/incremental/`、缺失的 `[profile.dev]` 优化，以及过期的 `cargoy setup` 受管块。

3. **为什么几个 worktree 下来硬盘瞬间少了几百 GB？**
   并发 AI Agent 会在每个 worktree 留下数 GB 的 `target/`，Cargo 1.100 还会按 crate 累积 `build/<crate>/<hash>`，而硬链接会让常规统计虚高。
   → **`cargoy gc`**：按 inode 对硬链接去重，默认跳过耗时巨大的 `MAIN` 全盘扫描（传 `--sizes` 统计），支持清理超过阈值的次级 worktree（`--stale-days`）或已合并且干净的 worktree（`--merged`，有未提交改动的标为 `[DIRTY ]` 并跳过），支持清理 Cargo 1.100 遗留的 per-crate 构建哈希（`--sweep-build-hashes`，每个 crate 始终保留最新一份），安全跳过断链（`[BROKEN]`），并通过 `--follow-symlinks-under` 白名单支持外置 `target/` 软链。

4. **为什么单仓、多 worktree 与不同系统的 Cargo 配置总是打架？**
   多 Agent 共用同一个 `CARGO_TARGET_DIR` 会触发 Cargo 文件锁竞争，而全局 `sccache` 又会让本地增量编辑直接报错。
   → **`cargoy init` 与 `cargoy setup`**：生成平台自适应的场景预设（`local-fast` 显式中和继承的全局 wrapper；`multi-worktree` 组合 `sccache` + `CARGO_INCREMENTAL=0`），不覆盖现有非 cargoy 配置（`--force` 先做无损备份），并幂等维护 Agent 指引规则块（支持 `cargoy setup --check` 只读校验）。

## 环境要求

- Python **3.11+**（使用标准库 `tomllib`，无第三方依赖）
- `PATH` 中有 `cargo` / `rustc`
- 可选：`git`（worktree 检测、`--merged` 与 `gc`）、`sccache`（`multi-worktree` 预设）、`cargo-nextest`（`cargoy nextest`）

已在 macOS（arm64）与 Windows（x86_64 MSVC）+ Rust 1.100.1 上验证；CI 在 Ubuntu、macOS、Windows 上运行单测与 CLI 端到端测试。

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
cargoy setup                               # 可选：写入/更新 AGENTS.md / CLAUDE.md 中的受管规则块
cargoy check                               # 压缩后的根因诊断（自动发现子目录 workspace）
cargoy gc --merged                         # 预演清理过期及已合并且干净的 worktree target/
```

## 命令

| 命令 | 用途 |
|---|---|
| `cargoy check [--dir PATH] [--format ai\|json] [--max-errors N] [--include-warnings] [--timeout S]` | 带压缩诊断的 `cargo check`（自动发现子目录 workspace 如 `src-tauri/Cargo.toml`；流式读取 stdout，超时或 `SIGINT`/`SIGTERM` 时保留已采集的诊断） |
| `cargoy clippy ...` | 带压缩诊断的 `cargo clippy`（支持 `--dir` 与子目录 workspace 自动发现） |
| `cargoy test ...` | 运行 `cargo test`，末尾追加精简的 libtest 摘要（失败项 + `test result:` 行） |
| `cargoy test --no-run` | 仅编译测试 |
| `cargoy nextest ...` | 运行 `cargo nextest run`，默认注入 `--status-level=fail` 并结构化提取失败/慢测试/超时详情（超时或中断也保留摘要，需安装 `cargo-nextest`） |
| `cargoy doctor [--sizes] [--format text\|json]` | 自动发现子目录 workspace（如 `src-tauri/Cargo.toml`），审计生效配置（含 `[build] incremental` 与 `sccache` 混合模式）、wrapper/incremental 冲突、断链 `target/` 软链与 Windows NTFS Junction、自定义 crates.io 镜像 TCP 连通性、`sccache` 多级缓存健康/默认 L0 占用率/S3 凭据/非缓存计数与 `SCCACHE_ENDPOINT` TCP 连通性、版本管理器 shim（`mise`/`asdf`/`rtx`/`vfox`/`scoop`，覆盖 `rustc`/`cargo`/`cargo-nextest`/`sccache`）、`rustup` 失效默认工具链、残留 `target/debug/incremental/` 与缺失或部分缺失的 `[profile.dev]` / `[profile.dev.package."*"]` 优化、`cargoy setup` 受管块版本漂移、Windows 卷类型（NTFS/ReFS）与 `LongPathsEnabled`、链接器/平台不匹配与 worktree（`--format json` 输出 `cargoy.doctor/1`；传 `--sizes` 统计递归 target 体积） |
| `cargoy init --profile local-fast [--linker auto\|default\|lld-link\|rust-lld\|mold\|lld] --write` | 增量 ON、`[build] rustc-wrapper = ""`（中和继承来的全局 sccache）、平台自适应链接器（Windows MSVC 默认保守保留 `link.exe`，可按需 `--linker lld-link`/`rust-lld`）、`debug = "line-tables-only"` |
| `cargoy init --profile multi-worktree [--linker ...] --write` | `rustc-wrapper = "sccache"`（从 PATH 解析）、`CARGO_INCREMENTAL = "0"`、按 worktree 隔离 `target/` |
| `cargoy setup [--check] [--dry-run] [--file PATH]` | 检查/创建/追加/更新已有的 `AGENTS.md`、`CLAUDE.md`、`.cursorrules`、`.github/copilot-instructions.md` 中的受管 `<!-- cargoy:managed:start/end -->` 规则块（都不存在时创建 `AGENTS.md`）；块外用户文本保持不变 |
| `cargoy gc [--apply] [--merged] [--sweep-build-hashes] [--sweep-incremental] [--sizes] [--stale-days N] [--follow-symlinks-under PATH] [--format text\|json] [--prune]` | 预演/删除根或子目录 workspace 下陈旧或已合并且干净（`--merged`）的次级 worktree `target/`、保留 worktree 下 Cargo 1.100 遗留的 per-crate `build/<crate>/<hash>` 缓存目录（`--sweep-build-hashes`，每个 crate 保留最新 hash），以及 sccache 启用且未开启增量时未使用的 `target/<profile>/incremental/`（`--sweep-incremental`）；按 inode 对硬链接去重；默认跳过 `MAIN` 递归扫描（传 `--sizes` 统计）；活跃树短路；断链软链与 Windows NTFS Junction 标记 `[BROKEN]` 且永不删除；软链/Junction 白名单支持 `--follow-symlinks-under`、`CARGOY_FOLLOW_SYMLINKS_UNDER` 或用户配置；Windows 删除自动处理只读属性与超长路径；`--format json` 输出 `cargoy.gc/1`；`--apply --prune` 同时执行 `git worktree prune` |

可选用户级默认配置位于 `~/.config/cargoy/config.toml`（Windows 下不存在时自动回退到 `%APPDATA%\cargoy\config.toml`，或通过 `$CARGOY_CONFIG` 指定、设为空字符串可禁用）：`[gc]` 支持 `follow_symlinks_under` 与 `stale_days`；`[doctor]` 支持 `ignore_advisories`（对应 `doctor` 输出的 `[code]` 标签）。CLI 参数优先级始终最高。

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

同一基准下，作者机器上热缓存单次调用的额外开销约 **+75 ms**（主要来自 Python 解释器启动），这也是编译型 Rust 二进制分发仍在路线图上的主要原因。

## 已知局限

- MVP 为 Python 参考实现，要求 Python 3.11+；`bench/` 中热缓存额外开销约 75 ms/次（主要是解释器启动），编译型 Rust 二进制已在计划中。
- `--sweep-build-hashes` 针对 Cargo 1.100+ 的 per-crate `target/<profile>/build/<crate>/<16hex>` 布局；旧版 Cargo（`<1.100`）的 `deps/`/`.fingerprint/` 以及交叉编译 `target/<triple>/<profile>` 暂未纳入清扫。
- 子目录 workspace 自动发现仅向下探测 `--dir` 下一级目录（以及当前 git worktree 内向上父目录）；更深层的 monorepo 需显式传 `--dir` 或 `--manifest-path`。
- 压缩与级联折叠采用启发式规则并刻意保守；更重视完整性而非简洁时可加 `--no-cascade-fold`。
- `doctor` 使用 `tomllib` 解析 Cargo 配置链；Python < 3.11 时配置审计会静默降级。
- CI 在 Ubuntu/macOS/Windows 上跑 CLI 端到端测试；已在 macOS（arm64）与 Windows（x86_64 MSVC）真机验证。
- 构建脚本、链接器或 wrapper 失败且没有 `compiler-message` JSON 时，诊断通过 `[cargo stderr]` 呈现而非压缩；已有编译诊断时也会提取 cargo 层面的 `error:` 行作为补充根因。

## Agent 技能

面向 AI Agent 的工作流规则在 [`SKILL.md`](SKILL.md)（`cargoy-rust-build`）中。可将其加入 Agent 的 skills 目录，或在 `AGENTS.md` 中引用。

## 许可证

双许可，任选其一：[MIT](LICENSE-MIT) 或 [Apache-2.0](LICENSE-APACHE)。
