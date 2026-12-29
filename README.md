# cargoy

English | [简体中文](README.zh-CN.md)

**`cargoy` (*"cargo why?"*) — filling the gaps Cargo leaves behind in AI-assisted & multi-worktree Rust workflows.**

Cargo excels at building Rust. `cargoy` complements it with the missing layer of **explainability**, **safe defaults**, and **worktree disk hygiene** — without replacing Cargo, rewriting `rustc`, or running a build daemon.

> Status: **early MVP (0.8.0)**. Python reference implementation, single file, zero pip dependencies. The public interface is small and may evolve before 1.0. Real-repository benchmarks and a compiled (Rust) distribution are planned.

## Why (`cargo why?`)

1. **Why did my build fail behind 1,000 lines of noise?**
   `cargo check --message-format=json` floods context windows with cascading symptoms and compiler boilerplate.
   → **`cargoy check` / `build` / `clippy` / `test` / `nextest`** drops exact duplicates, prioritizes root-cause errors (`E0432`/`E0433`/`E0412`…) with span labels, carets, and fix hints, conservatively folds downstream symptoms, hides warnings while errors remain, auto-discovers subdirectory workspaces (`src-tauri/Cargo.toml`, or pass `--dir`), emits live file-lock alerts + silent progress heartbeats (`--heartbeat`, `--quiet`), flushes partial diagnostics on `--timeout` / interrupt, and configures `nextest` with `--status-level=fail` + structured failure summaries.

2. **Why did `sccache` exit 101 / miss cache / build slowly?**
   `sccache` refuses `CARGO_INCREMENTAL=1` (exit 101 with zero compiler diagnostics), linkers differ by OS (`mold` is Linux-only), version-manager shims add per-call startup latency, and unconfigured `[profile.dev]` bloats `target/`.
   → **`cargoy doctor`** resolves your *effective* Cargo config in Cargo's exact merge order (project → ancestors → `$CARGO_HOME/config.toml` → env), runs independent `rustc`/mirror/`sccache` probes concurrently, checks `SCCACHE_ENDPOINT` TCP reachability + L0 disk capacity (`>= 90%`) + remote L1 zero-hit anomalies (`[sccache-l1-zero-hit]`), flags shims (`mise`/`asdf`/`rtx`/`vfox`/`scoop`), detects stale `target/debug/incremental/` under `sccache`, recommends `[profile.dev]` tuning, and spots drifted `cargoy setup` blocks.

3. **Why did my disk lose hundreds of GB across worktrees?**
   Parallel AI agents leave behind multi-GB `target/` dirs per worktree, Cargo 1.100 accumulates per-unit `build/<crate>/<hash>` dirs, and hardlinks or APFS clones skew naive byte walks.
   → **`cargoy gc`** deduplicates hardlinks by inode, skips scanning `MAIN` unless `--sizes` is passed, skips targets with an active `.cargo-lock` (`[BUSY  ]`), reclaims stale secondary worktree targets (`--stale-days`) or clean merged ones (`--merged` or strict `--merged-only`, optionally scoped with `--match PATTERN`; protecting dirty worktrees as `[DIRTY ]`, and optionally removing clean merged worktree dirs via `--remove-merged-worktrees`), prunes old Cargo 1.100 build hashes per compilation unit (`--sweep-build-hashes` or `--superseded` regardless of age, always preserving the newest hash per unit), sweeps unused `incremental/` dirs (`--sweep-incremental`), supports multi-repo sweeping via `--scan-root` / `--all`, reports actual physical disk freed alongside logical reclaimed bytes, respects broken symlinks (`[BROKEN]`), and safely supports external targets via `--follow-symlinks-under`.

4. **Why do Cargo configs conflict across single-repo, multi-worktree, and OSes?**
   Sharing one `CARGO_TARGET_DIR` across parallel agents triggers Cargo lock contention, while global `sccache` breaks local incremental edits.
   → **`cargoy init` & `cargoy setup`** generate platform-adaptive presets (`local-fast` neutralizes inherited wrappers; `multi-worktree` pairs `sccache` with `CARGO_INCREMENTAL=0`), back up existing configs without clobbering, and keep agent rules blocks synced idempotently (`cargoy setup --check`).

## Requirements

- Python **3.11+** (uses stdlib `tomllib`; no third-party dependencies)
- `cargo` / `rustc` on `PATH`
- Optional: `git` (worktree detection, `--merged`, and `gc`), `sccache` (`multi-worktree` preset), `cargo-nextest` (`cargoy nextest`)

Verified on macOS (arm64) and Windows (x86_64 MSVC) with Rust 1.100.1; CI runs unit tests and CLI e2e on Ubuntu, macOS, and Windows.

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
cargoy setup                               # optional: add/update the managed cargoy block in AGENTS.md/CLAUDE.md
cargoy check                               # compact root-cause diagnostics (auto-discovers subdir workspaces)
cargoy gc --merged                         # dry-run stale & clean merged worktree targets
```

## Commands

| Command | Purpose |
|---|---|
| `cargoy check [--dir PATH] [--format ai\|json] [--max-errors N] [--include-warnings] [--timeout S] [--heartbeat S] [--quiet]` | `cargo check` with compressed diagnostics (auto-discovers subdirectory workspaces like `src-tauri/Cargo.toml`; streams stdout, emits live file-lock alerts + silent progress heartbeats, and flushes partial diagnostics on timeout or `SIGINT`/`SIGTERM`) |
| `cargoy build ...` | `cargo build` with compressed diagnostics, elapsed time, and live file-lock/heartbeat handling |
| `cargoy clippy ...` | `cargo clippy` with compressed diagnostics and `--` forwarding (`cargoy clippy --all-targets -- -D warnings`) |
| `cargoy test ...` | Runs `cargo test`, preserving `-p pkg -- --ignored` forwarding and appending a concise libtest tail (failures + `test result:` line) |
| `cargoy test --no-run` | Compiles tests only |
| `cargoy nextest ...` | Runs `cargo nextest run` with `--status-level=fail` by default, `--` forwarding, structured failure/slow/timeout summarization (including on timeout/interrupt), and compressed diagnostics (requires `cargo-nextest`) |
| `cargoy doctor [--sizes] [--format text\|json]` | Discovers subdirectory workspaces (e.g. `src-tauri/Cargo.toml`), audits effective Cargo config (including `[build] incremental` and hybrid `sccache` mode), runs `rustc`/mirror/`sccache` probes concurrently, flags wrapper/incremental conflicts, broken `target/` symlinks/Windows NTFS junctions, custom crates.io mirror TCP reachability, `sccache` multi-level health/default L0 utilization/remote L1 zero-hit anomalies/S3 credentials/non-cacheable counts/`SCCACHE_ENDPOINT` TCP reachability, version-manager shims (`mise`/`asdf`/`rtx`/`vfox`/`scoop` across `rustc`/`cargo`/`cargo-nextest`/`sccache`), missing `rustup` default toolchains, stale `target/debug/incremental/` & missing or partial `[profile.dev]` / `[profile.dev.package."*"]` tuning, drifted `cargoy setup` blocks, Windows NTFS/ReFS & `LongPathsEnabled`, linker/OS mismatch, and worktrees (`--format json` emits `cargoy.doctor/1`; pass `--sizes` for recursive target sizes) |
| `cargoy init --profile local-fast [--linker auto\|default\|lld-link\|rust-lld\|mold\|lld] --write` | Incremental ON, `[build] rustc-wrapper = ""` (neutralizes an inherited global sccache), platform-adaptive linker (keeps MSVC `link.exe` by default on Windows unless `--linker lld-link`/`rust-lld` is passed), `debug = "line-tables-only"` |
| `cargoy init --profile multi-worktree [--linker ...] --write` | `rustc-wrapper = "sccache"` (resolved via PATH), `CARGO_INCREMENTAL = "0"`, per-worktree `target/` guidance |
| `cargoy setup [--check] [--dry-run] [--file PATH]` | Check/create/append/update a managed `<!-- cargoy:managed:start/end -->` rules block in existing `AGENTS.md`, `CLAUDE.md`, `.cursorrules`, `.github/copilot-instructions.md` (or create `AGENTS.md`); user text outside the block is preserved |
| `cargoy gc [--apply] [--merged\|--merged-only] [--match PATTERN] [--remove-merged-worktrees] [--sweep-build-hashes] [--superseded] [--sweep-incremental] [--scan-root PATH] [--all] [--sizes] [--stale-days N] [--follow-symlinks-under PATH] [--format text\|json] [--prune]` | Dry-run/delete stale or clean merged (`--merged`, or strict `--merged-only`) secondary worktree `target/` dirs, optionally filtered by branch/path glob or substring (`--match`), optionally removing clean merged worktree dirs via `--remove-merged-worktrees`; skips targets with an active `.cargo-lock` (`[BUSY  ]`); prunes old Cargo 1.100 build hashes grouped per compilation unit (`--sweep-build-hashes`, or `--superseded` immediately regardless of age, always keeping newest per unit), and unused `target/<profile>/incremental/` dirs under sccache (`--sweep-incremental`); sweep multiple repos via `--scan-root PATH` or `--all` (`[gc] scan_roots`); deduplicates hardlinks by inode and reports `actual_disk_freed_bytes` (surfacing APFS clone sharing); skips `MAIN` scan unless `--sizes` is passed; broken symlinks/NTFS junctions show `[BROKEN]` and are never pruned; `--format json` emits `cargoy.gc/1`; `--apply --prune` also runs `git worktree prune` |

Optional user defaults live in `~/.config/cargoy/config.toml` (falling back to `%APPDATA%\cargoy\config.toml` on Windows, or `$CARGOY_CONFIG`, set empty to disable): `[gc]` supports `follow_symlinks_under`, `scan_roots` (used by `--all`), and `stale_days`; `[doctor]` supports `ignore_advisories` (using the `[code]` tags printed by `doctor`). CLI flags always take precedence.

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
- `--format json` returns a stable object: `schema` (`"cargoy.check/1"`), `ok` (false whenever cargo fails, even without compiler diagnostics), `cargo_rc`, `elapsed_s`, `stats` (`raw_bytes`, `raw_diagnostic_bytes`, …), `errors`, `warnings`, optional per-diagnostic `caret`/`context`/`related`/`downstream`, plus optional `timed_out` / `interrupted` / `stderr_tail` / `test_output` when relevant. Header compression stats are shown only when compiler diagnostics exist (`raw_diagnostic_bytes > 0`); clean builds show elapsed time instead.
- Cargo-level stderr errors (e.g. a failing build script) are still surfaced as `[cargo stderr]` even when compiler diagnostics were parsed; dedup keys include both line and column.
- Exit code: `0` on success; otherwise cargo's exit code (typically `101`) or `1`.

### Compression measurements

Reproduce with `python3 bench/bench_compression.py` (runs real `cargo` on a throwaway crate with seeded errors; isolated `CARGO_HOME`):

| Case | Raw cargo JSON | Diagnostic JSON | `cargoy` AI output | Reduction | `cargoy` JSON |
|---|---:|---:|---:|---:|---:|
| 2 mirrored `E0308` errors | 6553 B | 6506 B | 290 B | -95.5% | 520 B |
| 3 distinct `E0308` errors | 5971 B | 5924 B | 425 B | -92.8% | 703 B |
| clean crate | 895 B | 0 B | 23 B | n/a | 200 B |

Warm-cache overhead in the same harness is roughly **+75 ms** per invocation on the author's machine (dominated by Python interpreter startup), which is the main reason a compiled Rust binary stays on the roadmap.

## Known limitations

- MVP is a Python reference implementation requiring Python 3.11+; warm-cache overhead is ~75 ms per invocation in `bench/` (dominated by interpreter startup); a compiled Rust binary is planned.
- `--sweep-build-hashes` / `--superseded` target Cargo 1.100+ `target/<profile>/build/<crate>/<16hex>` directories (grouped per compilation unit); legacy Cargo `<1.100` `deps/`/`.fingerprint/` layouts and nested `<triple>/<profile>` cross-compile targets are not swept yet.
- Subdirectory workspace discovery checks one directory level below `--dir` (plus parent directories within the git worktree); deeper monorepos need `--dir` or `--manifest-path`.
- Compression and cascade folding are heuristic and intentionally conservative; use `--no-cascade-fold` when exact diagnostic listing matters more than brevity.
- `doctor` parses the Cargo config chain with `tomllib`; on Python < 3.11 config auditing degrades silently.
- CI runs CLI e2e on Ubuntu/macOS/Windows; real-device verification covers macOS (arm64) and Windows (x86_64 MSVC).
- Build-script/linker/wrapper failures without `compiler-message` JSON are surfaced through `[cargo stderr]` rather than compressed; cargo-level `error:` lines are still extracted even when compiler diagnostics exist.

## Agent skill

The workflow rules for AI agents live in [`SKILL.md`](SKILL.md) (`cargoy-rust-build`). Add it to your agent's skills directory or reference it from `AGENTS.md`.

## License

Dual-licensed under either of [MIT](LICENSE-MIT) or [Apache-2.0](LICENSE-APACHE), at your option.
