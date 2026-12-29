---
name: cargoy-rust-build
description: Run token-efficient Rust check/clippy/test diagnostics and manage worktree build presets via the `cargoy` CLI. Returns deduplicated root-cause errors (with expected/found span labels and rustc fix suggestions), bounded JSON for scripts, sccache/incremental/linker conflict audits via `cargoy doctor`, and git worktree target/ cleanup. Use whenever editing or verifying Rust code in an AI coding loop, or when builds fail due to sccache/incremental settings or target/ dirs grow across worktrees.
compatibility: Requires `cargoy` on PATH (Python 3.11+ for the current script) and cargo/rustc; git for worktree features; sccache for the multi-worktree preset. Harness-agnostic; any shell-capable agent.
license: MIT OR Apache-2.0
metadata:
  version: "0.8.0"
  author: "yuqu"
  last_updated: "2026-12-29"
  agent_created: "true"
---

# cargoy — AI-Native Rust Build Workflow

Use `cargoy` instead of raw `cargo check` / `cargo build` / `cargo clippy` / `cargo test` to keep build feedback under ~500 tokens and avoid `sccache`/worktree conflicts.

## Core Commands

- **Fast compile check & build (default for edit-fix loop)**:
  ```bash
  cargoy check
  cargoy check --dir path/to/repo
  cargoy build -p my-crate
  ```
  Automatically discovers subdirectory Cargo workspaces (e.g. `src-tauri/Cargo.toml`) unless `--manifest-path` is passed. Returns deduplicated root-cause errors with full message (including `expected X, found Y` span labels), exact `file:line:col`, code line with a `^^^` caret marker, up to 2 continuation lines for multi-line spans, related non-primary span labels, and rustc `fix:` suggestions (hiding warnings until errors reach 0). Identical errors (same file + code + message) fold with line hints; downstream symptoms (`E0599`/`E0308`/`E0277`/...) after a preceding root cause in the same file fold into it as `+N downstream: CODE@Lline` (pass `--no-cascade-fold` for exact listing). Header lines show elapsed time (`(1.8s)`), and byte/token reduction stats are shown only when compiler diagnostics were compressed (`raw_diagnostic_bytes > 0`).

- **Structured JSON output (for scripts/harnesses)**:
  ```bash
  cargoy check --format json
  ```
  Includes `schema` (`"cargoy.check/1"`), `ok` (false whenever cargo fails, even with zero compiler diagnostics), `cargo_rc`, `elapsed_s`, `stats` (including `raw_diagnostic_bytes`), `errors`, `warnings`, optional per-diagnostic `caret`/`context`/`related`/`downstream`, and `stderr_tail` when cargo failed without diagnostics or a build-script error would otherwise be hidden.

- **Clippy / test / nextest**:
  ```bash
  cargoy clippy --all-targets -- -D warnings
  cargoy test                # runs tests; appends concise libtest tail (failures + `test result:` line)
  cargoy test -p crate_a -- --ignored --nocapture
  cargoy test --no-run       # compile tests only, no execution
  cargoy test --nocapture    # libtest flags are routed after `--` automatically
  cargoy nextest             # runs `cargo nextest run` when installed (faster parallel test runner)
  ```
  Extra arguments and `--` separators are preserved cleanly for `clippy`, `test`, and `nextest` (`cargoy test -p pkg -- --ignored`, `cargoy clippy -- -D warnings`). `cargoy nextest` injects `--status-level=fail` by default (unless `--status-level` or `NEXTEST_STATUS_LEVEL` is set), drops `PASS` noise, preserves all `FAIL`/`TIMEOUT`/`LEAK`/`SLOW` headlines and panic/assertion snippets, and still emits summaries on timeout or interrupt. Pass `--timeout SECONDS` to `check`/`build`/`clippy`/`test`/`nextest` to abort a long build cleanly and flush diagnostics collected so far (partial output is also flushed on `SIGINT`/`SIGTERM`). Live `Blocking waiting for file lock` warnings and 30s silent progress heartbeats print to `stderr` automatically (customize with `--heartbeat N` or suppress with `--quiet`).

- **Environment & conflict audit** (discovers subdirectory workspaces such as `src-tauri/Cargo.toml`, resolves effective Cargo config in Cargo's merge order including `[build] incremental`: project → ancestors → `$CARGO_HOME/config.toml` → env; runs independent `rustc`/mirror/`sccache` probes concurrently; flags `sccache` + `CARGO_INCREMENTAL=1` conflicts while recognizing `[build] incremental = true` hybrid mode, broken `target/` symlinks and Windows NTFS junctions, unreachable custom crates.io mirrors, `mold` off Linux, Cranelift on non-nightly, shared `CARGO_TARGET_DIR` across worktrees, missing sccache binary; probes `sccache --show-stats --stats-format json`, default L0 disk usage & capacity utilization, remote L1 zero-hit anomalies (`[sccache-l1-zero-hit]`), S3 credentials, non-cacheable counts, and `SCCACHE_ENDPOINT` TCP reachability; warns with stable advisory codes on version-manager/scoop shims, missing `rustup` default toolchains, stale `target/debug/incremental/` under sccache, missing or partial `[profile.dev]` / `[profile.dev.package."*"]` tuning, and drifted `cargoy setup` blocks; reports Windows NTFS/ReFS & `LongPathsEnabled`):
  ```bash
  cargoy doctor              # fast default (skips recursive target/ size walks; still reports L0 sccache usage)
  cargoy doctor --sizes      # also compute recursive target/ sizes (slower on external/USB disks)
  cargoy doctor --format json # emits schema "cargoy.doctor/1"
  ```

- **Generate platform-adaptive `.cargo/config.toml` preset** (refuses to overwrite a non-cargoy config unless `--force` is passed; backups are timestamped when needed; supports `--linker auto|default|msvc|lld-link|rust-lld|mold|lld`):
  - Single-repo rapid edits (incremental ON, inherited `rustc-wrapper` neutralized via `[build] rustc-wrapper = ""`, fast OS linker):
    ```bash
    cargoy init --profile local-fast --write
    ```
  - Multi-agent `git worktree` parallel dev (sccache via PATH, incremental OFF, per-worktree target/):
    ```bash
    cargoy init --profile multi-worktree --write
    ```

- **Teach your agent (managed instruction block, idempotent)**:
  ```bash
  cargoy setup --check     # exit 0 if agent guide blocks are up to date, 1 if missing/outdated
  cargoy setup --dry-run   # preview which agent files would be created/appended/updated
  cargoy setup             # writes a managed <!-- cargoy:managed:start/end --> block
  cargoy setup --file docs/AGENT.md
  ```
  Existing `AGENTS.md`/`CLAUDE.md`/`.cursorrules`/`.github/copilot-instructions.md` are updated in place; if none exist, `AGENTS.md` is created. User text outside the managed block is preserved.

- **Reclaim stale worktree `target/` disk space** (discovers subdirectory workspaces like `src-tauri/Cargo.toml`; deduplicates hardlinked files by inode; skips `MAIN` recursive size scan unless `--sizes` is passed; active trees short-circuit on the first recent file; targets with an active `.cargo-lock` are marked `[BUSY  ]` and skipped automatically; broken `target/` symlinks show `[BROKEN]` and are never pruned; symlinked `target/` dirs are skipped unless allowlisted via `--follow-symlinks-under`, `CARGOY_FOLLOW_SYMLINKS_UNDER`, or `~/.config/cargoy/config.toml`; reports both logical bytes and `actual_disk_freed_bytes` to surface APFS clone block sharing):
  ```bash
  cargoy gc                                                      # dry-run (stale secondary worktrees)
  cargoy gc --merged                                             # dry-run also including clean merged worktrees (dirty ones skipped as [DIRTY ])
  cargoy gc --merged-only                                        # dry-run selecting ONLY clean merged secondary worktrees (never unmerged stale ones)
  cargoy gc --merged-only --match 'codex/p0-*'                   # scope cleanup by branch/path glob or substring
  cargoy gc --remove-merged-worktrees                            # dry-run/apply also removing clean merged worktree directories via `git worktree remove`
  cargoy gc --sweep-build-hashes                                 # dry-run pruning stale Cargo 1.100 build/<crate>/<hash> dirs per compilation unit (keeps newest per unit)
  cargoy gc --superseded                                         # immediately prune older superseded hashes per compilation unit regardless of --stale-days
  cargoy gc --sweep-incremental                                  # dry-run also pruning unused target/<profile>/incremental/ dirs under sccache
  cargoy gc --scan-root ~/vibeCodeing --merged-only --superseded # discover and sweep across all Rust repos under PATH
  cargoy gc --all --merged-only                                  # sweep all repos under `[gc] scan_roots` in ~/.config/cargoy/config.toml
  cargoy gc --format json                                        # emits schema "cargoy.gc/1"
  cargoy gc --apply                                              # delete selected targets
  cargoy gc --apply --prune                                      # also run `git worktree prune` for missing worktree metadata
  cargoy gc --follow-symlinks-under /path/to/external-targets    # dry-run including symlinked targets under PATH
  ```

- **Optional user config (`~/.config/cargoy/config.toml`, Windows fallback `%APPDATA%\cargoy\config.toml`, or `$CARGOY_CONFIG`)**:
  Supports `[gc]` (`follow_symlinks_under = [...]`, `scan_roots = [...]`, `stale_days = 3.0`) and `[doctor]` (`ignore_advisories = ["shim"]`). CLI flags override config values; set `CARGOY_CONFIG=""` to disable.

## Agent Rules

1. Always run `cargoy check` first after editing `.rs` files; fix root-cause errors (`E0432`/`E0433`/`E0412`/`E0405`/`E0425`) before downstream type errors (`E0308`/`E0599`/`E0277`).
2. Only pass `--include-warnings` after `cargoy check` returns `OK` (exit 0).
3. Trust the exit code and the `ok` field: `FAIL` with `[cargo stderr]` means cargo itself failed (bad manifest, wrapper/sccache refusal, build script) even though no compiler diagnostics were parsed.
4. Never set a shared `CARGO_TARGET_DIR` across parallel worktree agents; use the `multi-worktree` preset (`sccache` + `CARGO_INCREMENTAL=0`) or per-worktree `target/` + `cargoy gc`.
5. If `cargoy doctor` reports a conflict, apply its fix hint (`cargoy init --profile local-fast --write` for config-level sccache/mold issues; unset `RUSTC_WRAPPER`/`CARGO_INCREMENTAL` for env-level ones) and re-run `cargoy doctor` before building.
