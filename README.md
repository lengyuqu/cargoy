# cargoy

**AI-native Rust build workflow CLI** — token-efficient diagnostics, scene-based Cargo presets, effective-config auditing, and worktree `target/` hygiene for AI coding loops.

> Status: **early MVP (0.1.2)**. Python reference implementation, single file, zero pip dependencies. The public interface is small and may evolve before 1.0. Real-repository benchmarks and a compiled (Rust) distribution are planned.

## Why

Rust edit → `cargo check` → read diagnostics → fix loops hit three practical problems when driven by AI agents or run across many `git worktree`s:

1. **Noisy diagnostics.** `cargo check --message-format=json` is verbose; a few cascading errors can produce thousands of lines and waste context tokens. `cargoy check` compresses the stream: duplicate diagnostics are dropped, only identical duplicate cascades are folded, root-cause spans/suggestions are kept, and warnings stay hidden while errors remain.
2. **Hidden configuration conflicts.** `sccache` refuses incremental builds (`CARGO_INCREMENTAL=1` → exit 101, zero compiler diagnostics); linkers are OS-specific (`mold` is Linux-only); Cranelift needs nightly; shared `CARGO_TARGET_DIR` across parallel worktrees causes Cargo lock contention. `cargoy doctor` resolves the *effective* Cargo config (project → ancestors → `$CARGO_HOME/config.toml` → env) and reports conflicts with fixes.
3. **Worktree disk growth.** Every worktree can carry a multi-GB `target/`. `cargoy gc` finds stale secondary worktree targets, skips symlinked targets, and reclaims space.

It does **not** rewrite `rustc`, add language features, run a build server, or replace `sccache`/linkers/cargo caches. It only composes existing tools with better defaults for agent-driven workflows.

## Requirements

- Python **3.11+** (uses stdlib `tomllib`; no third-party dependencies)
- `cargo` / `rustc` on `PATH`
- Optional: `git` (worktree detection and `gc`), `sccache` (`multi-worktree` profile)

Verified on macOS (arm64) with Rust 1.100.1. Linux uses the same code paths. The Windows preset/linker branch is implemented but has not been runtime-tested yet.

## Install

From source (editable install with [uv](https://docs.astral.sh/uv/) or pipx):

```bash
git clone https://github.com/lengyuqu/cargoy.git
cd cargoy
uv tool install --editable .
# or: pipx install .
```

Without a package manager, run the script directly:

```bash
python3 cargoy.py --version
```

## Quick start

```bash
cd <your-rust-repo>
cargoy doctor                              # read-only audit; exits 1 on conflicts
cargoy init --profile local-fast --write   # writes .cargo/config.toml (backs up existing to config.toml.bak)
cargoy check                               # compact root-cause diagnostics
```

## Commands

| Command | Purpose |
|---|---|
| `cargoy check [--format ai\|json] [--max-errors N] [--include-warnings]` | `cargo check` with compressed diagnostics |
| `cargoy clippy ...` | `cargo clippy` with compressed diagnostics |
| `cargoy test ...` | Runs `cargo test`, appends a concise libtest tail (failures + `test result:` line) |
| `cargoy test --no-run` | Compiles tests only |
| `cargoy doctor` | Audits effective Cargo config, wrapper/incremental conflicts, linker/OS mismatch, toolchain issues, worktree target sizes |
| `cargoy init --profile local-fast --write` | Incremental ON, `[build] rustc-wrapper = ""` (neutralizes an inherited global sccache), platform-adaptive linker, `debug = "line-tables-only"` |
| `cargoy init --profile multi-worktree --write` | sccache wrapper ON, `CARGO_INCREMENTAL = "0"`, per-worktree `target/` guidance |
| `cargoy gc [--apply] [--stale-days N]` | Dry-run/delete stale secondary worktree `target/` dirs (staleness from newest file in the tree; symlinked targets are skipped) |

Extra arguments are forwarded to cargo (`cargoy clippy --all-targets`). For `test`, libtest flags such as `--nocapture`, `--test-threads`, `--exact`, `--skip` are routed after `--` automatically; you can also write `cargoy test -- --nocapture`.

### Diagnostic output

```text
[cargoy] FAIL: 1 root err
1. E0308 src/main.rs:4:21 | mismatched types: expected `String`, found `i32`
   code: let v: String = a::x();
   fix : try using a conversion method: .to_string() (MaybeIncorrect)
```

- The headline includes the primary span label (`expected X, found Y`), which plain `mismatched types` messages omit.
- `fix` keeps the suggestion's context message and rustc's applicability hint.
- Folding requires the **same file + code + full message**; distinct root causes are never merged.
- `--format json` returns a stable object: `ok` (false whenever cargo fails, even without compiler diagnostics), `cargo_rc`, `stats`, `errors`, `warnings`, plus `stderr_tail` / `test_output` when relevant.
- Exit code: `0` on success; otherwise cargo's exit code (typically `101`) or `1`.

### Compression measurements

On a synthetic probe crate (not a representative benchmark yet):

| Case | Raw cargo JSON | `cargoy check` | Reduction |
|---|---|---|---|
| 2 mirrored `E0308` errors | 5.9 KB | 169 B | -97.2% |
| 3 distinct `E0308` errors | 8.0 KB | 515 B | -93.7% |

A reproducible real-repository benchmark harness (single repo and multi-worktree) is planned.

## Known limitations

- MVP is a Python reference implementation; startup is tens of milliseconds and requires Python 3.11+.
- Compression is heuristic and intentionally conservative.
- `doctor` parses the Cargo config chain with `tomllib`; on Python < 3.11 config auditing degrades silently.
- No MCP server / watch mode yet.
- Windows runtime behavior is untested.
- Diagnostics from build scripts or rustc failures without `compiler-message` JSON are surfaced through `[cargo stderr]` rather than compressed.

## Agent skill

The workflow rules for AI agents live in [`SKILL.md`](SKILL.md) (`cargoy-rust-build`). Add it to your agent's skills directory or reference it from `AGENTS.md`.

## 中文简介

`cargoy` 是面向 AI 编程循环的 Rust 构建工作流 CLI：压缩 `cargo check/clippy/test` 诊断（去重、仅在完整消息相同时折叠、保留 `expected/found` 与修复建议）、按场景生成 `.cargo/config.toml`（单仓增量 / 多 worktree + sccache）、按 Cargo 配置合并顺序审计冲突（如全局 sccache 与项目 `CARGO_INCREMENTAL=1` 的 exit 101 冲突），以及清理陈旧 worktree 的 `target/`。不重写 rustc、不替代 sccache/链接器，只做 AI 反馈层与安全默认值。当前为 Python 3.11+ 单文件 MVP。

## License

Dual-licensed under either of [MIT](LICENSE-MIT) or [Apache-2.0](LICENSE-APACHE), at your option.
