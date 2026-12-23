# cargoy

English | [简体中文](README.zh-CN.md)

**AI-native Rust build workflow CLI** — token-efficient diagnostics, scene-based Cargo presets, effective-config auditing, and worktree `target/` hygiene for AI coding loops.

> Status: **early MVP (0.4.0)**. Python reference implementation, single file, zero pip dependencies. The public interface is small and may evolve before 1.0. Real-repository benchmarks and a compiled (Rust) distribution are planned.

## Why

Rust edit → `cargo check` → read diagnostics → fix loops hit three practical problems when driven by AI agents or run across many `git worktree`s:

1. **Noisy diagnostics.** `cargo check --message-format=json` is verbose; a few cascading errors can produce thousands of lines and waste context tokens. `cargoy check` compresses the stream: duplicate diagnostics are dropped, only identical duplicate cascades are folded, root-cause spans/suggestions are kept, and warnings stay hidden while errors remain.
2. **Hidden configuration conflicts.** `sccache` refuses incremental builds (`CARGO_INCREMENTAL=1` → exit 101, zero compiler diagnostics); linkers are OS-specific (`mold` is Linux-only); Cranelift needs nightly; shared `CARGO_TARGET_DIR` across parallel worktrees causes Cargo lock contention. `cargoy doctor` resolves the *effective* Cargo config (project → ancestors → `$CARGO_HOME/config.toml` → env) and reports conflicts with fixes.
3. **Worktree disk growth.** Every worktree can carry a multi-GB `target/`. `cargoy gc` finds stale secondary worktree targets, skips symlinked targets, and reclaims space.

It does **not** rewrite `rustc`, add language features, run a build server, or replace `sccache`/linkers/cargo caches. It only composes existing tools with better defaults for agent-driven workflows.

## Requirements

- Python **3.11+** (uses stdlib `tomllib`; no third-party dependencies)
- `cargo` / `rustc` on `PATH`
- Optional: `git` (worktree detection and `gc`), `sccache` (`multi-worktree` profile), `cargo-nextest` (`cargoy nextest`)

Verified on macOS (arm64) with Rust 1.100.1; CI runs unit tests and CLI e2e on Ubuntu, macOS, and Windows. Windows linker preset generation has not been verified against a real MSVC toolchain yet.

## Install

Install directly from Git with [uv](https://docs.astral.sh/uv/) or pipx:

```bash
uv tool install git+https://github.com/lengyuqu/cargoy
# or: pipx install git+https://github.com/lengyuqu/cargoy
```

Or clone for an editable install:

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
cargoy init --profile local-fast --write   # writes .cargo/config.toml (refuses foreign configs without --force)
cargoy setup                               # optional: add the managed cargoy rules block to AGENTS.md/CLAUDE.md
cargoy check                               # compact root-cause diagnostics
```

## Commands

| Command | Purpose |
|---|---|
| `cargoy check [--format ai\|json] [--max-errors N] [--include-warnings] [--timeout S]` | `cargo check` with compressed diagnostics (streams stdout and flushes partial diagnostics on timeout or `SIGINT`/`SIGTERM`) |
| `cargoy clippy ...` | `cargo clippy` with compressed diagnostics |
| `cargoy test ...` | Runs `cargo test`, appends a concise libtest tail (failures + `test result:` line) |
| `cargoy test --no-run` | Compiles tests only |
| `cargoy nextest ...` | Runs `cargo nextest run` with compressed diagnostics and concise summary (requires `cargo-nextest`) |
| `cargoy doctor [--sizes]` | Discovers subdirectory workspaces (e.g. `src-tauri/Cargo.toml`), audits effective Cargo config, wrapper/incremental conflicts, broken `target/` symlinks, `sccache` multi-level health/hit stats, linker/OS mismatch, toolchain issues, and worktrees (pass `--sizes` for recursive target sizes) |
| `cargoy init --profile local-fast --write` | Incremental ON, `[build] rustc-wrapper = ""` (neutralizes an inherited global sccache), platform-adaptive linker, `debug = "line-tables-only"` |
| `cargoy init --profile multi-worktree --write` | `rustc-wrapper = "sccache"` (resolved via PATH), `CARGO_INCREMENTAL = "0"`, per-worktree `target/` guidance |
| `cargoy setup [--dry-run] [--file PATH]` | Create/append/update a managed `<!-- cargoy:managed:start/end -->` rules block in existing `AGENTS.md`, `CLAUDE.md`, `.cursorrules`, `.github/copilot-instructions.md` (or create `AGENTS.md`); user text outside the block is preserved |
| `cargoy gc [--apply] [--stale-days N] [--follow-symlinks-under PATH] [--prune]` | Dry-run/delete stale secondary worktree `target/` dirs across root or subdirectory workspaces (newest-file staleness; active trees short-circuit and show `skipped` for size; broken symlinks show `[BROKEN]` and are never pruned; symlinked targets are skipped unless allowlisted via `--follow-symlinks-under`, with shared targets protected; `--apply --prune` also runs `git worktree prune`) |

`init --write` refuses to overwrite an existing `.cargo/config.toml` that was not generated by cargoy unless `--force` is passed. Backups never clobber earlier backups: the first is `config.toml.bak`, later ones get timestamped names.

Extra arguments are forwarded to cargo (`cargoy clippy --all-targets`). For `test`, libtest flags such as `--nocapture`, `--test-threads`, `--exact`, `--skip` are routed after `--` automatically; you can also write `cargoy test -- --nocapture`.

### Diagnostic output

```text
[cargoy] FAIL: 1 root err
1. E0308 src/main.rs:4:21 | mismatched types: expected `String`, found `i32`
   code: let v: String = a::x();
                         ^^^^^^
   note: L4: expected due to this
   fix : try using a conversion method: .to_string() (MaybeIncorrect)
```

- The headline includes the primary span label (`expected X, found Y`), which plain `mismatched types` messages omit.
- Each diagnostic keeps a `^^^` caret marker under the primary span, up to two continuation lines for multi-line spans, and up to two non-primary span labels as `note:` entries.
- `fix` keeps the suggestion's context message and rustc's applicability hint; overlong messages/fixes are truncated.
- Identical errors (same file + code + message) fold with `@L` line hints. Downstream symptoms (`E0599`/`E0308`/`E0277`/`E0061`) that appear after a preceding root-cause error (unresolved import/type/name) in the same file fold into it as `+N downstream: CODE@Lline`; pass `--no-cascade-fold` for an exact listing. Distinct root causes are never merged.
- `--format json` returns a stable object: `schema` (`"cargoy.check/1"`), `ok` (false whenever cargo fails, even without compiler diagnostics), `cargo_rc`, `stats` (`raw_bytes`, `raw_diagnostic_bytes`, …), `errors`, `warnings`, optional per-diagnostic `caret`/`context`/`related`/`downstream`, plus optional `timed_out` / `interrupted` / `stderr_tail` / `test_output` when relevant. Header compression stats use diagnostic-only bytes (`raw_diagnostic_bytes`).
- Cargo-level stderr errors (e.g. a failing build script) are still surfaced as `[cargo stderr]` even when compiler diagnostics were parsed; dedup keys include both line and column.
- Exit code: `0` on success; otherwise cargo's exit code (typically `101`) or `1`.

### Compression measurements

Reproduce with `python3 bench/bench_compression.py` (runs real `cargo` on a throwaway crate with seeded errors; isolated `CARGO_HOME`):

| Case | Raw cargo JSON | Diagnostic JSON | `cargoy` AI output | Reduction | `cargoy` JSON |
|---|---:|---:|---:|---:|---:|
| 2 mirrored `E0308` errors | 6553 B | 6506 B | 290 B | -95.5% | 520 B |
| 3 distinct `E0308` errors | 5971 B | 5924 B | 425 B | -92.8% | 703 B |
| clean crate | 895 B | 0 B | 23 B | n/a | 200 B |

Warm-cache overhead in the same harness is roughly **+75 ms** per invocation on the author's machine (dominated by Python interpreter startup), which is the main reason a compiled distribution stays on the roadmap. A real-repository benchmark harness (single repo and multi-worktree) is still planned.

## Known limitations

- MVP is a Python reference implementation requiring Python 3.11+; warm-cache overhead is ~75 ms per invocation in `bench/` (dominated by interpreter startup).
- Compression and cascade folding are heuristic and intentionally conservative; use `--no-cascade-fold` when exact diagnostic listing matters more than brevity.
- `doctor` parses the Cargo config chain with `tomllib`; on Python < 3.11 config auditing degrades silently.
- No MCP server / watch mode yet.
- CI runs CLI e2e on Ubuntu/macOS/Windows; Windows linker preset generation has not been verified against a real MSVC toolchain.
- Build-script/wrapper failures without `compiler-message` JSON are surfaced through `[cargo stderr]` rather than compressed; actionably, cargo-level `error:` lines are extracted even when compiler diagnostics exist.

## Agent skill

The workflow rules for AI agents live in [`SKILL.md`](SKILL.md) (`cargoy-rust-build`). Add it to your agent's skills directory or reference it from `AGENTS.md`.

## License

Dual-licensed under either of [MIT](LICENSE-MIT) or [Apache-2.0](LICENSE-APACHE), at your option.
