#!/usr/bin/env python3
"""
cargoy — AI-Native Rust Build Base MVP (Zero-Dependency CLI)

Solves three concrete pain points in AI-assisted & multi-worktree Rust workflows:
1. Scene-based presets (`local-fast` vs `multi-worktree`) with platform-adaptive linkers,
   explicitly avoiding the `sccache` + incremental compilation conflict. `local-fast`
   also neutralizes an inherited `[build] rustc-wrapper` (e.g. a global sccache config).
2. AI-friendly diagnostic compression (`cargoy check` / `clippy` / `test`): deduplicates,
   folds only true duplicate cascades (same file + code + full message), keeps root-cause
   spans and suggestions, strips verbose Cargo JSON noise (~95%+ token reduction), and
   never reports `OK` when Cargo itself failed (stderr tail is surfaced instead).
3. Worktree `target/` disk hygiene (`cargoy gc`, mtime taken from the newest file in the
   tree, symlinked target dirs skipped) and effective-config auditing (`cargoy doctor`,
   resolving project → ancestor → $CARGO_HOME → env like Cargo does).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]


VERSION = "0.3.0"
SCHEMA_CHECK = "cargoy.check/1"

# Error codes that frequently cause downstream cascading noise in the same file
ROOT_CAUSE_PRIORITY = {
    "E0432": 1,  # unresolved import
    "E0433": 1,  # failed to resolve
    "E0412": 1,  # cannot find type
    "E0405": 2,  # cannot find trait
    "E0425": 2,  # cannot find value
    "E0422": 2,  # cannot find struct/variant
    "E0599": 3,  # no method named
    "E0308": 3,  # mismatched types
    "E0061": 3,  # wrong number of arguments
    "E0277": 4,  # trait bound not satisfied
}

# Codes treated as possible downstream symptoms of a root-cause error in the same file.
DOWNSTREAM_CODES = {"E0599", "E0308", "E0061", "E0277", "E0609", "E0562"}

MAX_MESSAGE_CHARS = 300
MAX_SNIPPET_CHARS = 120
MAX_FIX_CHARS = 160
MAX_HELP_CHARS = 200


@dataclass
class CompactDiagnostic:
    level: str
    code: str
    message: str
    file: str
    line: int
    col: int
    snippet: str = ""
    caret: str = ""
    context: list[str] = field(default_factory=list)
    related: list[str] = field(default_factory=list)
    fix: str = ""
    help_text: str = ""
    folded_count: int = 0
    extra_lines: list[int] = field(default_factory=list)
    downstream: list[tuple[str, int]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "level": self.level,
            "code": self.code,
            "loc": f"{self.file}:{self.line}:{self.col}" if self.file else "",
            "msg": self.message,
        }
        if self.snippet:
            d["code_line"] = self.snippet
        if self.caret:
            d["caret"] = self.caret
        if self.context:
            d["context"] = self.context
        if self.related:
            d["related"] = self.related
        if self.fix:
            d["fix"] = self.fix
        elif self.help_text:
            d["help"] = self.help_text
        if self.folded_count > 0:
            d["folded"] = self.folded_count
            if self.extra_lines:
                d["also_lines"] = self.extra_lines[:5]
        if self.downstream:
            d["downstream"] = [{"code": c, "line": l} for c, l in self.downstream[:10]]
        return d


@dataclass
class CargoConfigSource:
    path: Path
    data: dict[str, Any]
    text: str


def detect_platform() -> tuple[str, str]:
    sys_name = platform.system().lower()
    if sys_name.startswith("darwin"):
        os_key = "macos"
    elif sys_name.startswith("windows"):
        os_key = "windows"
    else:
        os_key = "linux"
    arch = platform.machine().lower()
    return os_key, arch


def detect_best_linker(os_key: str) -> dict[str, Any]:
    """Return platform-adaptive linker recommendation and cargo config lines."""
    if os_key == "linux":
        clang = shutil.which("clang")
        mold = shutil.which("mold")
        lld = shutil.which("lld") or shutil.which("ld.lld")
        if mold and clang:
            return {
                "name": "mold (via clang)",
                "available": True,
                "target_cfg": 'target.\'cfg(target_os = "linux")\'',
                "linker": "clang",
                "rustflags": ["-C", "link-arg=-fuse-ld=mold"],
                "note": "Fastest linker on Linux.",
            }
        if mold:
            return {
                "name": "mold (via gcc)",
                "available": True,
                "target_cfg": 'target.\'cfg(target_os = "linux")\'',
                "linker": None,
                "rustflags": ["-C", "link-arg=-fuse-ld=mold"],
                "note": "Using mold via default cc driver (install clang if gcc < 12 rejects -fuse-ld=mold).",
            }
        if lld and clang:
            return {
                "name": "lld (via clang)",
                "available": True,
                "target_cfg": 'target.\'cfg(target_os = "linux")\'',
                "linker": "clang",
                "rustflags": ["-C", "link-arg=-fuse-ld=lld"],
                "note": "Fast LLVM linker; install mold for even faster incremental links.",
            }
        return {
            "name": "system default (ld)",
            "available": False,
            "target_cfg": 'target.\'cfg(target_os = "linux")\'',
            "linker": None,
            "rustflags": [],
            "note": "Install `mold` + `clang` (e.g. apt/pacman/brew) for 3-10x faster linking.",
        }

    if os_key == "macos":
        # Apple ld-prime (Xcode 15+) is already very fast; mold is not recommended on macOS
        lld = shutil.which("ld64.lld")
        return {
            "name": "Apple ld-prime (native)" if not lld else "Apple ld-prime (native; ld64.lld detected)",
            "available": True,
            "target_cfg": 'target.\'cfg(target_os = "macos")\'',
            "linker": None,
            "rustflags": [],
            "note": "macOS uses Apple's fast ld-prime by default + unpacked split-debuginfo (mold is Linux-only).",
        }

    # Windows
    host = ""
    if shutil.which("rustc"):
        _, out, _ = run_cmd_capture(["rustc", "-vV"])
        for line in out.splitlines():
            if line.startswith("host:"):
                host = line.split(":", 1)[1].strip()
                break
    is_gnu = "gnu" in host
    lld_link = shutil.which("lld-link")
    if is_gnu:
        return {
            "name": "windows-gnu default (or rust-lld)",
            "available": True,
            "target_cfg": 'target.\'cfg(target_os = "windows")\'',
            "linker": None,
            "rustflags": [],
            "note": "windows-gnu target: keep the GNU linker or set `linker = \"rust-lld\"` explicitly; lld-link is MSVC-only.",
        }
    if lld_link:
        return {
            "name": "lld-link",
            "available": True,
            "target_cfg": 'target.\'cfg(target_os = "windows")\'',
            "linker": "lld-link",
            "rustflags": [],
            "note": "Fast LLVM linker on Windows (MSVC target). The Rust 1.90 rust-lld default applies only to x86_64-unknown-linux-gnu, not Windows.",
        }
    return {
        "name": "rust-lld / MSVC link.exe",
        "available": True,
        "target_cfg": 'target.\'cfg(target_os = "windows")\'',
        "linker": None,
        "rustflags": [],
        "note": "No lld-link on PATH: install LLVM lld-link, use MSVC link.exe, or point `linker` at rustc's bundled rust-lld explicitly (rust-lld is not the Windows default).",
    }


def run_cmd_capture(cmd: list[str], cwd: Path | None = None) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", f"command not found: {cmd[0]}"


def dir_stats(path: Path) -> tuple[int, float]:
    """Return (total_bytes, latest_mtime) for a real directory tree, never following symlinks."""
    if not path.exists() or path.is_symlink():
        return 0, 0.0
    total = 0
    try:
        latest = path.stat().st_mtime
    except OSError:
        return 0, 0.0
    stack: list[Path] = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_mtime > latest:
                        latest = st.st_mtime
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(Path(entry.path))
                    elif stat.S_ISREG(st.st_mode):
                        total += st.st_size
        except OSError:
            continue
    return total, latest


def dir_stale_scan(path: Path, stale_before: float) -> tuple[bool, int, float]:
    """Check whether a target tree is stale, short-circuiting on the first recent entry.

    Returns (is_stale, total_bytes, latest_mtime). Active trees return as soon as any
    non-symlink entry (or the root itself) has mtime >= stale_before, with bytes skipped
    (0). Stale trees are fully walked so the returned size is exact for reporting/deletion.
    """
    if not path.exists() or path.is_symlink():
        return False, 0, 0.0
    try:
        root_mtime = path.stat().st_mtime
    except OSError:
        return False, 0, 0.0
    if root_mtime >= stale_before:
        return False, 0, root_mtime
    total = 0
    latest = root_mtime
    stack: list[Path] = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_mtime >= stale_before:
                        return False, 0, st.st_mtime
                    if st.st_mtime > latest:
                        latest = st.st_mtime
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(Path(entry.path))
                    elif stat.S_ISREG(st.st_mode):
                        total += st.st_size
        except OSError:
            continue
    return True, total, latest


def dir_size_bytes(path: Path) -> int:
    return dir_stats(path)[0]


def fmt_bytes(n: int) -> str:
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f}{unit}" if unit != "B" else f"{int(val)}B"
        val /= 1024.0
    return f"{n}B"


def get_git_worktrees(cwd: Path) -> list[dict[str, str]]:
    rc, out, _ = run_cmd_capture(["git", "worktree", "list", "--porcelain"], cwd=cwd)
    if rc != 0:
        return []
    worktrees: list[dict[str, str]] = []
    cur: dict[str, str] = {}
    for line in out.splitlines():
        line = line.strip()
        if not line:
            if cur:
                worktrees.append(cur)
                cur = {}
            continue
        if line.startswith("worktree "):
            cur["path"] = line[len("worktree ") :].strip()
        elif line.startswith("branch "):
            cur["branch"] = line[len("branch ") :].strip()
        elif line.startswith("HEAD "):
            cur["head"] = line[len("HEAD ") :].strip()
        elif line in ("bare", "detached", "prunable"):
            cur[line] = "true"
    if cur:
        worktrees.append(cur)
    return worktrees


# ---------------------------------------------------------------------------
# Cargo effective configuration resolution
# ---------------------------------------------------------------------------


def _load_toml(path: Path) -> dict[str, Any]:
    if tomllib is None:
        return {}
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read_cfg(path: Path) -> CargoConfigSource:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        text = ""
    return CargoConfigSource(path=path, data=_load_toml(path), text=text)


def cargo_config_chain(cwd: Path) -> list[CargoConfigSource]:
    """Config files Cargo merges, ordered from highest priority (closest) to lowest."""
    chain: list[CargoConfigSource] = []
    seen: set[Path] = set()
    for d in [cwd, *cwd.parents]:
        for name in ("config.toml", "config"):
            p = d / ".cargo" / name
            if p.is_file():
                rp = p.resolve()
                if rp not in seen:
                    seen.add(rp)
                    chain.append(_read_cfg(p))
                break
    cargo_home = Path(os.environ.get("CARGO_HOME") or (Path.home() / ".cargo"))
    for name in ("config.toml", "config"):
        p = cargo_home / name
        if p.is_file():
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                chain.append(_read_cfg(p))
            break
    return chain


def _effective_rustc_wrapper(chain: list[CargoConfigSource]) -> tuple[str, str]:
    if "RUSTC_WRAPPER" in os.environ:
        return os.environ["RUSTC_WRAPPER"].strip(), "env RUSTC_WRAPPER"
    for src in chain:
        build = src.data.get("build")
        if isinstance(build, dict) and isinstance(build.get("rustc-wrapper"), str):
            return build["rustc-wrapper"].strip(), str(src.path)
    return "", "default (no wrapper)"


def _effective_workspace_wrapper(chain: list[CargoConfigSource]) -> tuple[str, str]:
    if "RUSTC_WORKSPACE_WRAPPER" in os.environ:
        return os.environ["RUSTC_WORKSPACE_WRAPPER"].strip(), "env RUSTC_WORKSPACE_WRAPPER"
    for src in chain:
        build = src.data.get("build")
        if isinstance(build, dict) and isinstance(build.get("rustc-workspace-wrapper"), str):
            return build["rustc-workspace-wrapper"].strip(), str(src.path)
    return "", "default (no workspace wrapper)"


def _effective_incremental(chain: list[CargoConfigSource], cwd: Path) -> tuple[str, str]:
    """Return (value, source). value is '' when Cargo's dev default (implicit incremental) applies.

    Precedence mirrors Cargo: env CARGO_INCREMENTAL -> config [env] CARGO_INCREMENTAL ->
    explicit Cargo.toml [profile.dev].incremental -> config-chain [profile.dev].incremental
    (config profiles act as defaults that Cargo.toml can override) -> implicit dev default.
    """
    if "CARGO_INCREMENTAL" in os.environ:
        return os.environ["CARGO_INCREMENTAL"].strip(), "env CARGO_INCREMENTAL"
    for src in chain:
        env_tbl = src.data.get("env")
        if isinstance(env_tbl, dict) and "CARGO_INCREMENTAL" in env_tbl:
            raw = env_tbl["CARGO_INCREMENTAL"]
            if isinstance(raw, dict):
                raw = raw.get("value", "")
            return str(raw).strip(), f"{src.path} [env]"
    manifest = cwd / "Cargo.toml"
    if manifest.is_file():
        m = _load_toml(manifest)
        prof = m.get("profile") if isinstance(m.get("profile"), dict) else {}
        dev = prof.get("dev") if isinstance(prof.get("dev"), dict) else {}
        inc = dev.get("incremental")
        if isinstance(inc, bool):
            return ("1" if inc else "0"), f"{manifest} [profile.dev].incremental"
    for src in chain:
        prof = src.data.get("profile") if isinstance(src.data.get("profile"), dict) else {}
        dev = prof.get("dev") if isinstance(prof.get("dev"), dict) else {}
        inc = dev.get("incremental")
        if isinstance(inc, bool):
            return ("1" if inc else "0"), f"{src.path} [profile.dev].incremental"
    return "", "default (cargo dev default: implicit incremental)"


def _effective_target_dir(chain: list[CargoConfigSource]) -> tuple[str, str]:
    env_val = os.environ.get("CARGO_TARGET_DIR", "").strip()
    if env_val:
        return env_val, "env CARGO_TARGET_DIR"
    for src in chain:
        build = src.data.get("build")
        if isinstance(build, dict) and isinstance(build.get("target-dir"), str) and build["target-dir"].strip():
            return build["target-dir"].strip(), str(src.path)
        env_tbl = src.data.get("env")
        if isinstance(env_tbl, dict) and "CARGO_TARGET_DIR" in env_tbl:
            raw = env_tbl["CARGO_TARGET_DIR"]
            if isinstance(raw, dict):
                raw = raw.get("value", "")
            if str(raw).strip():
                return str(raw).strip(), f"{src.path} [env]"
    return "", "default (per-worktree target/)"


def _iter_strings(obj: Any) -> Iterator[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _iter_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _iter_strings(v)


def _config_mention(chain: list[CargoConfigSource], needles: tuple[str, ...]) -> tuple[Path, str] | None:
    """Search parsed TOML values (comments are ignored) across all effective config files."""
    for src in chain:
        for s in _iter_strings(src.data):
            low = s.lower()
            if any(n in low for n in needles):
                return src.path, s
    return None


def _is_sccache(wrapper: str) -> bool:
    if not wrapper:
        return False
    return Path(wrapper).name.lower().startswith("sccache")


def _wrapper_binary_exists(wrapper: str) -> bool:
    p = Path(wrapper)
    if p.is_absolute() or os.sep in wrapper:
        return p.exists()
    return shutil.which(wrapper) is not None


def _disp_path(p: Path, cwd: Path) -> str:
    try:
        rp = p.resolve()
        return str(rp.relative_to(cwd.resolve()))
    except Exception:
        return str(p)


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


def cmd_doctor(args: argparse.Namespace) -> int:
    cwd = Path(args.dir).resolve()
    os_key, arch = detect_platform()
    linker = detect_best_linker(os_key)

    rustc = shutil.which("rustc")
    cargo = shutil.which("cargo")
    sccache = shutil.which("sccache")

    rustc_ver = "missing"
    if rustc:
        _, out, _ = run_cmd_capture(["rustc", "--version"])
        rustc_ver = out.strip() or "installed"

    chain = cargo_config_chain(cwd)
    wrapper, wrapper_src = _effective_rustc_wrapper(chain)
    ws_wrapper, ws_wrapper_src = _effective_workspace_wrapper(chain)
    inc_val, inc_src = _effective_incremental(chain, cwd)
    target_dir, target_src = _effective_target_dir(chain)

    def _fmt_src(src: str) -> str:
        head = src.split(" ")[0]
        if os.path.isabs(head):
            show = _disp_path(Path(head), cwd)
            if show == str(Path(head)):
                home = str(Path.home())
                if show.startswith(home + os.sep):
                    show = "~" + show[len(home) :]
            return show + src[len(head) :]
        return src

    print(f"[cargoy doctor] platform={os_key}/{arch}")
    print(f"  rustc      : {rustc_ver}")
    print(f"  cargo      : {'ok' if cargo else 'missing'}")
    print(f"  sccache    : {sccache or 'not installed'}")
    print(f"  linker     : {linker['name']} ({linker['note']})")
    print(f"  wrapper    : {wrapper or '(disabled)'} <- {_fmt_src(wrapper_src)}")
    if ws_wrapper:
        print(f"  ws-wrapper : {ws_wrapper} <- {_fmt_src(ws_wrapper_src)}")
    inc_show = inc_val if inc_val else "unset (implicit dev incremental)"
    print(f"  incremental: {inc_show} <- {_fmt_src(inc_src)}")
    if target_dir:
        print(f"  target-dir : {target_dir} <- {_fmt_src(target_src)}")

    conflicts: list[str] = []
    advisories: list[str] = []

    wrapper_entries: list[tuple[str, str, str]] = []
    if wrapper:
        kind = "RUSTC_WRAPPER" if wrapper_src == "env RUSTC_WRAPPER" else "build.rustc-wrapper"
        wrapper_entries.append((wrapper, wrapper_src, kind))
    if ws_wrapper:
        kind = (
            "RUSTC_WORKSPACE_WRAPPER"
            if ws_wrapper_src == "env RUSTC_WORKSPACE_WRAPPER"
            else "build.rustc-workspace-wrapper"
        )
        wrapper_entries.append((ws_wrapper, ws_wrapper_src, kind))

    sccache_wrappers = [(w, s, k) for w, s, k in wrapper_entries if _is_sccache(w)]
    uses_sccache = bool(sccache_wrappers)
    inc_on = inc_val in ("1", "true")
    inc_off = inc_val in ("0", "false")

    missing_reported: set[str] = set()
    for w, w_src, kind in sccache_wrappers:
        if not _wrapper_binary_exists(w):
            if w not in missing_reported:
                missing_reported.add(w)
                conflicts.append(
                    f"WRAPPER MISSING: {kind} is `{w}` ({_fmt_src(w_src)}) but the binary was not found. "
                    "Install sccache or disable the wrapper (`cargoy init --profile local-fast --write`)."
                )
        if inc_on:
            if w_src.startswith("env "):
                hint = (
                    f"{kind} comes from the environment and overrides project config: "
                    "unset it in the shell or use the `multi-worktree` profile (CARGO_INCREMENTAL=0)."
                )
            else:
                hint = (
                    "Fix: run `cargoy init --profile local-fast --write` (writes [build] rustc-wrapper = \"\" to "
                    "neutralize an inherited wrapper), or use `multi-worktree` (CARGO_INCREMENTAL=0)."
                )
            conflicts.append(
                f"CONFLICT: sccache wrapper `{w}` ({kind}, {_fmt_src(w_src)}) with incremental enabled "
                f"(value {inc_val} from {_fmt_src(inc_src)}). sccache refuses incremental builds "
                f"(exit 101, zero compiler diagnostics). {hint}"
            )
    if uses_sccache and not inc_on and not inc_off:
        advisories.append(
            "sccache is active with Cargo's implicit incremental dev builds: sccache only caches the "
            "non-incremental units. For worktree/CI workloads prefer `CARGO_INCREMENTAL=0` (the `multi-worktree` profile)."
        )

    mold_hit = _config_mention(chain, ("fuse-ld=mold",))
    if mold_hit and os_key != "linux":
        conflicts.append(
            f"PLATFORM MISMATCH: {_disp_path(mold_hit[0], cwd)} configures `mold` (found `{mold_hit[1]}`), "
            f"which is Linux-only; current OS is {os_key}. Run `cargoy init --profile local-fast --write` to regenerate "
            "a platform-adaptive config."
        )

    cranelift_hit = _config_mention(chain, ("cranelift",))
    if cranelift_hit and "nightly" not in rustc_ver:
        conflicts.append(
            f"TOOLCHAIN CONFLICT: {_disp_path(cranelift_hit[0], cwd)} references Cranelift backend but rustc is "
            f"`{rustc_ver}` (not nightly). Cranelift is nightly-only; keep stable for team/CI reliability."
        )

    worktrees = get_git_worktrees(cwd)
    if len(worktrees) > 1:
        total_target = 0
        print(f"  worktrees ({len(worktrees)} detected):")
        for wt in worktrees:
            wt_path = Path(wt["path"])
            t_dir = wt_path / "target"
            sz, _ = dir_stats(t_dir)
            total_target += sz
            branch = wt.get("branch", "detached").replace("refs/heads/", "")
            print(f"    - {branch:<24} {fmt_bytes(sz):>8}  {wt_path}")
        if target_dir:
            conflicts.append(
                f"MULTI-AGENT LOCK RISK: CARGO_TARGET_DIR=`{target_dir}` ({_fmt_src(target_src)}) is shared across "
                f"{len(worktrees)} worktrees. Parallel agents will block on Cargo's file lock. Prefer per-worktree "
                "target/ + shared sccache (or per-worktree targets with `cargoy gc`)."
            )
        if not uses_sccache:
            advisories.append(
                f"{len(worktrees)} worktrees detected (total target/ {fmt_bytes(total_target)}) without sccache. "
                "Consider `cargoy init --profile multi-worktree --write` to share compiled deps without lock contention."
            )

    if conflicts:
        print("\n[conflicts]")
        for i, w in enumerate(conflicts, 1):
            print(f"  {i}. {w}")
    if advisories:
        print("\n[advisories]")
        for i, w in enumerate(advisories, 1):
            print(f"  {i}. {w}")
    if not conflicts:
        print("\n[ok] No configuration conflicts detected.")
        return 0
    return 1


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


def generate_config_toml(profile: str, os_key: str) -> str:
    linker = detect_best_linker(os_key)
    lines: list[str] = [
        f"# Generated by cargoy v{VERSION} (profile: {profile}, platform: {os_key})",
        "# Safe defaults: avoids sccache+incremental conflict and hardcoding Linux-only linkers.",
        "",
    ]

    if profile == "local-fast":
        lines.extend(
            [
                "[build]",
                "# Neutralize any inherited [build] rustc-wrapper (e.g. a global sccache in $CARGO_HOME/config.toml):",
                "# sccache refuses incremental builds, so local-fast disables the wrapper explicitly.",
                'rustc-wrapper = ""',
                "",
                "[env]",
                "# Keep incremental compilation ON for fast single-repo micro-edits (do NOT pair with sccache)",
                'CARGO_INCREMENTAL = "1"',
                "",
            ]
        )
    elif profile == "multi-worktree":
        lines.extend(
            [
                "[build]",
                "# Resolve sccache from PATH so this config stays portable across machines and CI runners.",
                'rustc-wrapper = "sccache"',
                "",
                "[env]",
                "# REQUIRED for sccache: sccache cannot cache incremental compilation artifacts",
                'CARGO_INCREMENTAL = "0"',
                "",
                "# Note for Multi-Agent worktrees:",
                "# Do NOT force a single shared CARGO_TARGET_DIR across concurrent agents (causes Cargo lock contention).",
                "# Keep per-worktree target/ + shared sccache, and periodically run `cargoy gc --apply`.",
                "",
            ]
        )

    # Platform-adaptive linker block
    if linker["linker"] or linker["rustflags"]:
        lines.append(f"[{linker['target_cfg']}]")
        if linker["linker"]:
            lines.append(f'linker = "{linker["linker"]}"')
        if linker["rustflags"]:
            flags_str = ", ".join(f'"{f}"' for f in linker["rustflags"])
            lines.append(f"rustflags = [{flags_str}]")
        lines.append("")
    else:
        lines.append(f"# Linker: {linker['name']} — {linker['note']}")
        lines.append("")

    # Fast dev profile hints (Cargo.toml / config.toml compatible profile overrides)
    lines.extend(
        [
            "[profile.dev]",
            "# Faster check/debug builds while preserving stack traces",
            'debug = "line-tables-only"',
        ]
    )
    if os_key == "macos":
        lines.append('split-debuginfo = "unpacked"')
    lines.append("")
    return "\n".join(lines)


def _backup_config(cfg_file: Path, target_dir: Path) -> Path:
    """Back up an existing config without ever overwriting an earlier backup."""
    backup = target_dir / "config.toml.bak"
    if backup.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = target_dir / f"config.toml.bak-{stamp}"
        n = 2
        while backup.exists():
            backup = target_dir / f"config.toml.bak-{stamp}-{n}"
            n += 1
    shutil.copy2(cfg_file, backup)
    return backup


def cmd_init(args: argparse.Namespace) -> int:
    os_key, _ = detect_platform()
    if args.os:
        os_key = args.os
    content = generate_config_toml(args.profile, os_key)

    if args.profile == "multi-worktree" and not shutil.which("sccache"):
        print(
            "[cargoy] WARN: `sccache` not found on PATH; the multi-worktree preset will fail to build until it is installed.",
            file=sys.stderr,
        )

    if not args.write:
        print(f"# --- Preview (.cargo/config.toml) for profile={args.profile}, os={os_key} ---")
        print("# Pass `--write` to apply. An existing config is refused unless it was generated by cargoy")
        print("# or `--force` is given; any backup uses config.toml.bak (or a timestamped name if it exists).\n")
        print(content)
        return 0

    target_dir = Path(args.dir).resolve() / ".cargo"
    target_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = target_dir / "config.toml"
    legacy_cfg = target_dir / "config"
    if legacy_cfg.is_file():
        print(
            f"[cargoy] WARN: legacy {legacy_cfg} also exists; Cargo warns when both `.cargo/config` and "
            "`.cargo/config.toml` are present. Remove or migrate the legacy file.",
            file=sys.stderr,
        )

    if cfg_file.exists():
        existing = cfg_file.read_text(encoding="utf-8", errors="ignore")
        header = "\n".join(existing.splitlines()[:3])
        cargoy_generated = "# Generated by cargoy" in header
        if not cargoy_generated and not getattr(args, "force", False):
            print(
                f"[cargoy] ERROR: {cfg_file} exists and was not generated by cargoy; refusing to overwrite.",
                file=sys.stderr,
            )
            print(
                "[cargoy] Back it up or merge manually, or re-run with `--force` (a backup is written first).",
                file=sys.stderr,
            )
            return 1
        backup = _backup_config(cfg_file, target_dir)
        print(f"[cargoy] Backed up existing config to {backup}")

    cfg_file.write_text(content, encoding="utf-8")
    print(f"[cargoy] Wrote {cfg_file} (profile={args.profile}, os={os_key})")

    if args.profile == "local-fast" and os.environ.get("RUSTC_WRAPPER", "").strip():
        print(
            f"[cargoy] WARN: RUSTC_WRAPPER={os.environ['RUSTC_WRAPPER']!r} is set in the environment and overrides "
            "project config. Unset it (or use the multi-worktree profile) or sccache may reject incremental builds.",
            file=sys.stderr,
        )
    return 0


# ---------------------------------------------------------------------------
# setup (agent instruction files)
# ---------------------------------------------------------------------------

AGENT_GUIDE_FILES = (
    "AGENTS.md",
    "CLAUDE.md",
    ".cursorrules",
    ".github/copilot-instructions.md",
)
SETUP_START = "<!-- cargoy:managed:start -->"
SETUP_END = "<!-- cargoy:managed:end -->"
SETUP_BLOCK = f"""{SETUP_START}
## Rust build workflow (cargoy)

- Prefer `cargoy check` over raw `cargo check` after editing `.rs` files: it returns compact root-cause diagnostics (span labels with expected/found, caret + continuation lines, fix suggestions, downstream cascades folded into the root cause) and hides warnings while errors remain.
- Use `cargoy clippy --all-targets` and `cargoy test` (add `--no-run` for compile-only) for the same treatment. Pass `--include-warnings` only after errors reach 0. `cargoy check --format json` emits `schema: "cargoy.check/1"`.
- Trust the exit code and `ok` field: `FAIL` with `[cargo stderr]` means cargo itself failed (bad manifest, sccache wrapper refusal, build script) even when no compiler diagnostics were parsed.
- Run `cargoy doctor` to audit effective Cargo config (global vs project sccache/incremental conflicts, linker/OS mismatch, shared `CARGO_TARGET_DIR`). Apply its fix hint, e.g. `cargoy init --profile local-fast --write` (single repo) or `cargoy init --profile multi-worktree --write` (parallel git worktrees with sccache).
- Never share one `CARGO_TARGET_DIR` across parallel worktree agents; keep per-worktree `target/` and run `cargoy gc --apply` to reclaim stale secondary worktree targets.
- Full workflow: https://github.com/lengyuqu/cargoy/blob/main/SKILL.md
{SETUP_END}
"""


def _upsert_guide_block(text: str, block: str = SETUP_BLOCK) -> str:
    start = text.find(SETUP_START)
    end = text.find(SETUP_END)
    if start != -1 and end > start:
        after = text[end + len(SETUP_END) :].lstrip("\r\n")
        return text[:start] + block + ("\n" + after if after else "")
    base = text.rstrip("\r\n")
    if not base:
        return block
    return base + "\n\n" + block


def cmd_setup(args: argparse.Namespace) -> int:
    cwd = Path(args.dir).resolve()
    explicit = getattr(args, "files", None) or []
    if explicit:
        targets = [Path(f) if Path(f).is_absolute() else cwd / f for f in explicit]
    else:
        found = [cwd / rel for rel in AGENT_GUIDE_FILES if (cwd / rel).is_file()]
        targets = found if found else [cwd / "AGENTS.md"]

    dry_run = bool(getattr(args, "dry_run", False))
    for target in targets:
        if target.exists():
            old = target.read_text(encoding="utf-8", errors="ignore")
            new = _upsert_guide_block(old)
            if new == old:
                action = "unchanged"
            elif SETUP_START in old:
                action = "update"
            else:
                action = "append"
        else:
            new = SETUP_BLOCK
            action = "create"
        if dry_run:
            print(f"[cargoy setup] would {action} {target}")
            continue
        if action != "unchanged":
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(new, encoding="utf-8")
        print(f"[cargoy setup] {action} {target}")
    return 0


# ---------------------------------------------------------------------------
# Diagnostic compression
# ---------------------------------------------------------------------------


def _extract_primary_span(msg: dict[str, Any]) -> dict[str, Any] | None:
    spans = msg.get("spans") or []
    for sp in spans:
        if sp.get("is_primary"):
            return sp
    return spans[0] if spans else None


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def _compose_message(text: str, span: dict[str, Any] | None) -> str:
    """Attach the primary span label (e.g. `expected String, found i32`) and cap the length."""
    label = ((span or {}).get("label") or "").strip()
    composed = text
    if label and label.lower() not in text.lower():
        composed = f"{text}: {label}" if text else label
    return _truncate(composed, MAX_MESSAGE_CHARS)


def _extract_related(msg: dict[str, Any]) -> list[str]:
    """Collect short labels from non-primary spans (e.g. `expected due to this`)."""
    related: list[str] = []
    seen: set[str] = set()

    def push(span: dict[str, Any], is_primary: bool) -> None:
        if is_primary:
            return
        label = (span.get("label") or "").strip()
        if not label:
            return
        line = int(span.get("line_start") or 0)
        entry = f"L{line}: {label}" if line else label
        entry = _truncate(entry, 90)
        if entry not in seen:
            seen.add(entry)
            related.append(entry)

    for sp in msg.get("spans") or []:
        if isinstance(sp, dict):
            push(sp, bool(sp.get("is_primary")))
    for child in msg.get("children") or []:
        if not isinstance(child, dict):
            continue
        for sp in child.get("spans") or []:
            if isinstance(sp, dict):
                push(sp, False)
    return related[:2]


def _extract_fix_and_help(msg: dict[str, Any]) -> tuple[str, str]:
    fix = ""
    help_text = ""
    for child in msg.get("children") or []:
        c_level = child.get("level", "")
        c_msg = (child.get("message") or "").strip()
        for sp in child.get("spans") or []:
            repl = sp.get("suggested_replacement")
            if repl is not None and repl != "" and not fix:
                app = sp.get("suggestion_applicability", "")
                tag = "" if app == "MachineApplicable" else f" ({app})" if app else ""
                repl_s = repl.strip().replace("\r", "").replace("\n", "\\n")
                if len(repl_s) > 60:
                    repl_s = repl_s[:57] + "..."
                fix = f"{c_msg}: {repl_s}{tag}" if c_msg else f"{repl_s}{tag}"
        if not help_text and c_level in ("help", "note") and c_msg:
            if not c_msg.startswith("for more information about this error"):
                help_text = c_msg
    return _truncate(fix, MAX_FIX_CHARS), _truncate(help_text, MAX_HELP_CHARS)


def _extract_span_context(span: dict[str, Any] | None) -> tuple[str, str, list[str]]:
    """Return (code_line, caret_line, extra_lines) for a rustc span's snippet text."""
    if not span:
        return "", "", []
    texts = span.get("text") or []
    if not texts:
        return "", "", []
    first = texts[0] if isinstance(texts[0], dict) else {}
    raw = (first.get("text") or "").rstrip()
    stripped = raw.lstrip()
    indent = len(raw) - len(stripped)
    code_line = _truncate(stripped, MAX_SNIPPET_CHARS)
    try:
        hs = int(first.get("highlight_start") or 1)
        he = int(first.get("highlight_end") or hs)
    except (TypeError, ValueError):
        hs, he = 1, 1
    rel = max(0, min(hs - 1 - indent, len(code_line)))
    width = max(1, min(he - hs, max(1, len(code_line) - rel)))
    caret = " " * rel + "^" * width
    extra: list[str] = []
    for entry in texts[1:3]:
        if not isinstance(entry, dict):
            continue
        line = (entry.get("text") or "").strip()
        if line:
            extra.append(_truncate(line, MAX_SNIPPET_CHARS))
    return code_line, caret, extra


def compress_cargo_json_stream(
    lines: list[str],
    max_errors: int = 10,
    include_warnings: bool = False,
    fold_cascades: bool = True,
) -> dict[str, Any]:
    raw_bytes = sum(len(l.encode("utf-8")) for l in lines)
    raw_diagnostic_bytes = 0
    raw_errors = 0
    raw_warnings = 0
    dupes_dropped = 0
    folded_cascades = 0

    seen_keys: set[tuple[str, str, str, int, int, str]] = set()
    errors: list[CompactDiagnostic] = []
    warnings: list[CompactDiagnostic] = []

    for line in lines:
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue

        if obj.get("reason") != "compiler-message":
            continue
        raw_diagnostic_bytes += len(line.encode("utf-8"))
        msg = obj.get("message")
        if not isinstance(msg, dict):
            continue

        level = msg.get("level", "")
        if level not in ("error", "warning"):
            continue

        text = (msg.get("message") or "").strip()
        # Drop cargo/rustc summary boilerplate
        if text.startswith("aborting due to ") or text.startswith("could not compile "):
            continue
        if text.endswith("warning emitted") or text.endswith("warnings emitted"):
            continue

        code_obj = msg.get("code")
        code = code_obj.get("code", "") if isinstance(code_obj, dict) else ""
        if not code:
            code = "ERR" if level == "error" else "WARN"

        span = _extract_primary_span(msg)
        file_name = span.get("file_name", "") if span else ""
        line_no = int(span.get("line_start", 0)) if span else 0
        col_no = int(span.get("column_start", 0)) if span else 0
        message = _compose_message(text, span)

        if level == "error":
            raw_errors += 1
        else:
            raw_warnings += 1

        dedup_key = (level, code, file_name, line_no, col_no, message)
        if dedup_key in seen_keys:
            dupes_dropped += 1
            continue
        seen_keys.add(dedup_key)

        snippet, caret, context = _extract_span_context(span)
        related = _extract_related(msg)
        fix, help_text = _extract_fix_and_help(msg)

        diag = CompactDiagnostic(
            level=level,
            code=code,
            message=message,
            file=file_name,
            line=line_no,
            col=col_no,
            snippet=snippet,
            caret=caret,
            context=context,
            related=related,
            fix=fix,
            help_text=help_text,
        )
        if level == "error":
            errors.append(diag)
        else:
            warnings.append(diag)

    # Fold true duplicate cascades: same file + same code + same full message
    # (including span label, so distinct `expected X, found Y` errors stay separate).
    grouped_errors: dict[tuple[str, str, str], CompactDiagnostic] = {}
    folded_list: list[CompactDiagnostic] = []
    for err in errors:
        gkey = (err.file, err.code, err.message)
        if gkey in grouped_errors and err.file and err.line != grouped_errors[gkey].line:
            root = grouped_errors[gkey]
            root.folded_count += 1
            if err.line and err.line not in root.extra_lines:
                root.extra_lines.append(err.line)
            folded_cascades += 1
        else:
            if gkey not in grouped_errors:
                grouped_errors[gkey] = err
            folded_list.append(err)

    # Fold downstream symptoms (different message/code) into a preceding root cause in the
    # same file: root priority <= 2, symptom code in DOWNSTREAM_CODES, root.line <= err.line.
    # Disable with `fold_cascades=False` (`--no-cascade-fold`) when exact listing is needed.
    if fold_cascades and folded_list:
        roots_by_file: dict[str, list[CompactDiagnostic]] = {}
        for d in folded_list:
            if d.file and ROOT_CAUSE_PRIORITY.get(d.code, 99) <= 2:
                roots_by_file.setdefault(d.file, []).append(d)
        remaining: list[CompactDiagnostic] = []
        for err in folded_list:
            pr = ROOT_CAUSE_PRIORITY.get(err.code, 99)
            root: CompactDiagnostic | None = None
            if err.code in DOWNSTREAM_CODES and err.file and err.line > 0 and pr >= 3:
                candidates = [
                    r
                    for r in roots_by_file.get(err.file, [])
                    if r is not err
                    and r.line > 0
                    and r.line <= err.line
                    and ROOT_CAUSE_PRIORITY.get(r.code, 99) < pr
                ]
                if candidates:
                    root = max(
                        candidates,
                        key=lambda r: (r.line, -ROOT_CAUSE_PRIORITY.get(r.code, 99)),
                    )
            if root is not None:
                root.downstream.append((err.code, err.line))
                folded_cascades += 1
            else:
                remaining.append(err)
        folded_list = remaining

    # Prioritize root-cause error codes (unresolved imports/types before downstream type mismatches)
    folded_list.sort(key=lambda d: (ROOT_CAUSE_PRIORITY.get(d.code, 5), d.file, d.line))

    truncated_errors = max(0, len(folded_list) - max_errors)
    kept_errors = folded_list[:max_errors]

    # Hide warnings when errors exist unless explicitly requested
    hidden_warnings = 0
    kept_warnings: list[CompactDiagnostic] = []
    if kept_errors and not include_warnings:
        hidden_warnings = len(warnings)
    else:
        kept_warnings = warnings[:max_errors]
        hidden_warnings = max(0, len(warnings) - len(kept_warnings))

    return {
        "ok": len(kept_errors) == 0,
        "raw_bytes": raw_bytes,
        "raw_diagnostic_bytes": raw_diagnostic_bytes,
        "raw_errors": raw_errors,
        "raw_warnings": raw_warnings,
        "dupes_dropped": dupes_dropped,
        "folded_cascades": folded_cascades,
        "truncated_errors": truncated_errors,
        "hidden_warnings": hidden_warnings,
        "errors": kept_errors,
        "warnings": kept_warnings,
    }


def _tail_lines(text: str, n: int = 15) -> list[str]:
    lines = [l.rstrip() for l in text.splitlines() if l.strip()]
    return lines[-n:]


def _summarize_test_output(lines: list[str], max_lines: int = 15) -> list[str]:
    """libtest prints its failure blocks and final `test result:` line at the end; keep that tail."""
    clean = [l.rstrip() for l in lines if l.strip()]
    return clean[-max_lines:]


def render_ai_output(
    res: dict[str, Any],
    show_stats: bool = True,
    cargo_rc: int | None = None,
    stderr_tail: list[str] | None = None,
    test_lines: list[str] | None = None,
    subcmd: str | None = None,
) -> str:
    items: list[CompactDiagnostic] = res["errors"] + res["warnings"]
    body_lines: list[str] = []

    for idx, d in enumerate(items, 1):
        loc = f"{d.file}:{d.line}:{d.col}" if d.file else "<unknown>"
        prefix = "" if d.level == "error" else "[W] "
        suffix_parts: list[str] = []
        if d.folded_count > 0:
            also = ",".join(str(x) for x in d.extra_lines[:4])
            more = f" @L{also}" if also else ""
            suffix_parts.append(f"+{d.folded_count} similar{more}")
        if d.downstream:
            shown = ", ".join(f"{c}@L{ln}" for c, ln in d.downstream[:5])
            extra = f" +{len(d.downstream) - 5} more" if len(d.downstream) > 5 else ""
            suffix_parts.append(f"+{len(d.downstream)} downstream: {shown}{extra}")
        fold_suffix = f" ({'; '.join(suffix_parts)})" if suffix_parts else ""
        body_lines.append(f"{idx}. {prefix}{d.code} {loc} | {d.message}{fold_suffix}")
        if d.snippet:
            body_lines.append(f"   code: {d.snippet}")
            if d.caret:
                body_lines.append(f"         {d.caret}")
            for extra_line in d.context:
                body_lines.append(f"         {extra_line}")
        if d.related:
            body_lines.append(f"   note: {'; '.join(d.related)}")
        if d.fix:
            body_lines.append(f"   fix : {d.fix}")
        elif d.help_text:
            body_lines.append(f"   help: {d.help_text}")

    if res["truncated_errors"] > 0:
        body_lines.append(f"... +{res['truncated_errors']} more root errors omitted (use --max-errors to expand)")

    body = "\n".join(body_lines)
    tests_failed = bool(test_lines) and cargo_rc not in (None, 0)
    cargo_failed_without_diag = cargo_rc not in (None, 0) and res["ok"] and not test_lines
    ok = res["ok"] and cargo_rc in (None, 0)
    status = "OK" if ok else "FAIL"
    meta_parts = [f"{len(res['errors'])} root err"]
    if tests_failed:
        meta_parts.append("test run failed")
    elif cargo_failed_without_diag:
        meta_parts.append(f"cargo exited {cargo_rc} with no compiler diagnostics")
    if res["folded_cascades"]:
        meta_parts.append(f"{res['folded_cascades']} folded")
    if res["dupes_dropped"]:
        meta_parts.append(f"{res['dupes_dropped']} dupes")
    if res["hidden_warnings"]:
        meta_parts.append(f"{res['hidden_warnings']} warn hidden")
    elif res["warnings"]:
        meta_parts.append(f"{len(res['warnings'])} warn")

    header = f"[cargoy] {status}: " + ", ".join(meta_parts)
    sections = [header]
    if body:
        sections.append(body)
    if stderr_tail:
        sections.append("[cargo stderr]\n" + "\n".join(stderr_tail))
    if test_lines:
        label = f"[{subcmd or 'test'} output]"
        sections.append(label + "\n" + "\n".join(test_lines))

    raw_stat_bytes = res.get("raw_diagnostic_bytes") or res["raw_bytes"]
    if show_stats and raw_stat_bytes > 0:
        rendered_body = "\n".join(sections)
        out_bytes = len(rendered_body.encode("utf-8"))
        saved_pct = max(0.0, (1.0 - out_bytes / raw_stat_bytes) * 100.0)
        est_raw_tok = max(1, raw_stat_bytes // 4)
        est_out_tok = max(1, out_bytes // 4)
        sections[0] += f" | {fmt_bytes(raw_stat_bytes)} -> {fmt_bytes(out_bytes)} (-{saved_pct:.1f}%, ~{est_raw_tok}->{est_out_tok} tok)"

    return "\n".join(sections)


# Flags that belong to the libtest harness rather than to `cargo test` itself.
LIBTEST_FLAGS = (
    "--nocapture",
    "--test-threads",
    "--show-output",
    "--exact",
    "--ignored",
    "--include-ignored",
    "--skip",
    "--report-time",
    "--logfile",
    "--ensure-time",
    "--shuffle",
    "--shuffle-seed",
    "--test-threads",
    "--format",
    "--color",
)


def _split_test_args(extras: list[str], had_ddash: bool) -> tuple[list[str], list[str]]:
    """Split forwarded args into cargo args and libtest harness args.

    `cargoy test --no-run --nocapture`      -> cargo: [--no-run], harness: [--nocapture]
    `cargoy test -- --nocapture --exact f`  -> cargo: [],         harness: [--nocapture, --exact, f]
    """
    if had_ddash:
        return [], list(extras)
    cargo_args: list[str] = []
    harness_args: list[str] = []
    in_harness = False
    for arg in extras:
        if not in_harness and any(arg == f or arg.startswith(f + "=") for f in LIBTEST_FLAGS):
            in_harness = True
        (harness_args if in_harness else cargo_args).append(arg)
    return cargo_args, harness_args


_STDERR_ERROR_IGNORE_PREFIXES = (
    "error: could not compile",
    "error: aborting due to",
    "error: test failed, to rerun",
    "error: build failed",
)


def _stderr_root_errors(text: str) -> list[str]:
    """Extract actionable cargo stderr errors (e.g. build-script failures) when compiler diagnostics exist."""
    lines = [l.rstrip() for l in text.splitlines() if l.strip()]
    picked: list[str] = []
    for i, raw in enumerate(lines):
        s = raw.strip()
        if not s.startswith("error:") or s.startswith(_STDERR_ERROR_IGNORE_PREFIXES):
            continue
        if s not in picked:
            picked.append(_truncate(s, 240))
        if "custom build command" in s:
            tail = lines[i + 1 :]
            for j, extra in enumerate(tail):
                if "--- stderr" in extra:
                    for detail in tail[j + 1 : j + 7]:
                        d = detail.strip()
                        if d and d not in picked:
                            picked.append(_truncate(d, 240))
                    break
    return picked[:8]


def cmd_cargo_wrap(subcmd: str, args: argparse.Namespace) -> int:
    cargo_rc: int | None = None
    stderr_text = ""
    test_lines: list[str] = []

    if args.stdin:
        lines = sys.stdin.read().splitlines()
    else:
        if not shutil.which("cargo"):
            print("[cargoy] ERROR: `cargo` not found in PATH.", file=sys.stderr)
            return 127
        cargo_cmd = ["cargo", subcmd, "--message-format=json"]
        if subcmd == "test":
            cargo_args, harness_args = _split_test_args(args.cargo_args, args.had_ddash)
            cargo_cmd.extend(cargo_args)
            if harness_args:
                cargo_cmd.extend(["--", *harness_args])
        else:
            cargo_cmd.extend(args.cargo_args)
        proc = subprocess.run(
            cargo_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        cargo_rc = proc.returncode
        stderr_text = proc.stderr or ""
        lines = proc.stdout.splitlines()
        if subcmd == "test":
            non_json = [l for l in lines if l.strip() and not l.lstrip().startswith("{")]
            if non_json:
                test_lines = _summarize_test_output(non_json)

    res = compress_cargo_json_stream(
        lines,
        max_errors=args.max_errors,
        include_warnings=args.include_warnings,
        fold_cascades=not getattr(args, "no_cascade_fold", False),
    )

    cargo_failed = cargo_rc not in (None, 0)
    cargo_failed_without_diag = cargo_failed and res["ok"] and not test_lines
    stderr_tail: list[str] = []
    if cargo_failed and not test_lines:
        if res["errors"]:
            # Compiler diagnostics were parsed; only surface cargo-level errors that would
            # otherwise be hidden (e.g. a failing build script).
            stderr_tail = _stderr_root_errors(stderr_text)
        else:
            stderr_tail = _tail_lines(stderr_text, 15)

    ok = res["ok"] and cargo_rc in (None, 0)

    if args.format == "json":
        payload: dict[str, Any] = {
            "schema": SCHEMA_CHECK,
            "ok": ok,
            "cargo_rc": cargo_rc,
            "stats": {
                "raw_bytes": res["raw_bytes"],
                "raw_diagnostic_bytes": res["raw_diagnostic_bytes"],
                "raw_errors": res["raw_errors"],
                "folded_cascades": res["folded_cascades"],
                "dupes_dropped": res["dupes_dropped"],
                "hidden_warnings": res["hidden_warnings"],
            },
            "errors": [d.to_dict() for d in res["errors"]],
            "warnings": [d.to_dict() for d in res["warnings"]],
        }
        if stderr_tail:
            payload["stderr_tail"] = stderr_tail
        if test_lines:
            payload["test_output"] = test_lines
        print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    else:
        print(
            render_ai_output(
                res,
                show_stats=not args.no_stats,
                cargo_rc=cargo_rc,
                stderr_tail=stderr_tail,
                test_lines=test_lines,
                subcmd=subcmd,
            )
        )

    if args.stdin:
        return 0 if res["ok"] else 1
    return 0 if ok else (cargo_rc or 1)


# ---------------------------------------------------------------------------
# gc
# ---------------------------------------------------------------------------


def _prune_hint(prunable_count: int) -> None:
    if prunable_count > 0:
        print(
            f"[cargoy gc] {prunable_count} prunable worktree(s) detected; "
            "run `git worktree prune` (or `cargoy gc --apply --prune`) to drop stale metadata."
        )


def cmd_gc(args: argparse.Namespace) -> int:
    cwd = Path(args.dir).resolve()
    worktrees = get_git_worktrees(cwd)
    if not worktrees:
        t_dir = cwd / "target"
        if t_dir.exists():
            sz = dir_size_bytes(t_dir)
            print(f"[cargoy gc] Not a multi-worktree repo. Local target/: {fmt_bytes(sz)}")
        else:
            print("[cargoy gc] No git worktrees or target/ directory found.")
        return 0

    now = time.time()
    stale_sec = args.stale_days * 86400
    stale_before = now - stale_sec
    reclaimable = 0
    candidates: list[tuple[Path, str, int, float]] = []
    prunable = [wt for wt in worktrees if wt.get("prunable") == "true"]

    print(f"[cargoy gc] Scanning {len(worktrees)} worktrees (stale threshold: {args.stale_days}d)...")
    for idx, wt in enumerate(worktrees):
        wt_path = Path(wt["path"])
        t_dir = wt_path / "target"
        branch = wt.get("branch", "detached").replace("refs/heads/", "")
        if not t_dir.exists():
            continue
        if t_dir.is_symlink():
            print(f"  [SYMLINK] {branch:<22} {'skip':>8}  {t_dir} (symlinked target dir; never pruned)")
            continue
        is_main = idx == 0
        is_prunable = wt.get("prunable") == "true"
        if is_main or is_prunable:
            sz, latest = dir_stats(t_dir)
            is_stale = is_prunable and not is_main
        else:
            is_stale, sz, latest = dir_stale_scan(t_dir, stale_before)
        age_days = (now - latest) / 86400.0 if latest else float("inf")
        status = "STALE" if is_stale else ("MAIN" if is_main else "ACTIVE")
        size_text = fmt_bytes(sz) if (is_main or is_stale) else "skipped"
        print(f"  [{status:<6}] {branch:<22} {size_text:>8}  age={age_days:.1f}d  {t_dir}")
        if is_stale:
            reclaimable += sz
            candidates.append((t_dir, branch, sz, age_days))

    if not candidates:
        print("[cargoy gc] Nothing stale to clean.")
        _prune_hint(len(prunable))
        return 0

    if not args.apply:
        print(f"\n[cargoy gc] Dry-run: would reclaim {fmt_bytes(reclaimable)} across {len(candidates)} worktree(s). Pass `--apply` to delete.")
        _prune_hint(len(prunable))
        return 0

    reclaimed = 0
    failed = 0
    for t_dir, branch, sz, _ in candidates:
        if t_dir.is_symlink():
            print(f"  skipped {t_dir} ({branch}): became a symlink")
            failed += 1
            continue
        try:
            shutil.rmtree(t_dir)
        except OSError as exc:
            print(f"  FAILED  {t_dir} ({branch}): {exc}")
            failed += 1
            continue
        if t_dir.exists():
            print(f"  FAILED  {t_dir} ({branch}): still exists after removal")
            failed += 1
            continue
        reclaimed += sz
        print(f"  removed {t_dir} ({branch}, {fmt_bytes(sz)})")
    if getattr(args, "prune", False):
        rc, out, err = run_cmd_capture(["git", "worktree", "prune"], cwd=cwd)
        if rc == 0:
            print("[cargoy gc] Ran `git worktree prune` (stale worktree metadata removed).")
        else:
            detail = (err or out).strip().splitlines()
            print(f"[cargoy gc] WARN: `git worktree prune` failed (rc={rc}): {detail[0] if detail else ''}")
            failed += 1
    elif prunable:
        _prune_hint(len(prunable))
    summary = f"[cargoy gc] Reclaimed {fmt_bytes(reclaimed)}."
    if failed:
        summary += f" {failed} operation(s) failed."
    print(summary)
    return 1 if failed else 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="cargoy",
        description="AI-Native Rust Build Base MVP: scene presets, diagnostic compressor, worktree GC.",
    )
    p.add_argument("--version", action="version", version=f"cargoy {VERSION}")
    sub = p.add_subparsers(dest="command", required=True)

    # doctor
    p_doc = sub.add_parser("doctor", help="Audit effective Cargo config, linker, sccache/incremental conflicts, and worktrees.")
    p_doc.add_argument("--dir", default=".", help="Project directory (default: .)")
    p_doc.set_defaults(func=cmd_doctor)

    # init
    p_init = sub.add_parser("init", help="Generate scene-based .cargo/config.toml preset.")
    p_init.add_argument(
        "--profile",
        choices=["local-fast", "multi-worktree"],
        default="local-fast",
        help="local-fast (incremental ON + fast linker + wrapper neutralized) or multi-worktree (sccache + incremental OFF).",
    )
    p_init.add_argument("--os", choices=["linux", "macos", "windows"], default=None, help="Override detected OS.")
    p_init.add_argument("--dir", default=".", help="Project directory (default: .)")
    p_init.add_argument("--write", action="store_true", help="Write .cargo/config.toml (default is dry-run preview).")
    p_init.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing .cargo/config.toml not generated by cargoy (a backup is written first).",
    )
    p_init.set_defaults(func=cmd_init)

    # setup
    p_setup = sub.add_parser(
        "setup",
        help="Add/update a managed cargoy workflow block in agent instruction files (AGENTS.md, CLAUDE.md, ...).",
    )
    p_setup.add_argument("--dir", default=".", help="Project directory (default: .)")
    p_setup.add_argument(
        "--file",
        action="append",
        dest="files",
        default=None,
        help="Target instruction file (repeatable; relative to --dir or absolute).",
    )
    p_setup.add_argument("--dry-run", action="store_true", help="Show what would change without writing files.")
    p_setup.set_defaults(func=cmd_setup)

    # check / clippy / test
    for name, desc in (
        ("check", "Run `cargo check` with AI-compressed diagnostics (extra args forwarded to cargo)."),
        ("clippy", "Run `cargo clippy` with AI-compressed diagnostics (extra args forwarded to cargo)."),
        ("test", "Run `cargo test` with AI-compressed diagnostics + concise test summary (use --no-run for compile-only)."),
    ):
        pw = sub.add_parser(name, help=desc, allow_abbrev=False)
        pw.add_argument("--format", choices=["ai", "json"], default="ai", help="Output format (default: ai).")
        pw.add_argument("--max-errors", type=int, default=10, help="Max root errors to emit (default: 10).")
        pw.add_argument("--include-warnings", action="store_true", help="Show warnings even when errors exist.")
        pw.add_argument(
            "--no-cascade-fold",
            action="store_true",
            help="Disable folding downstream errors into a preceding root cause in the same file.",
        )
        pw.add_argument("--no-stats", action="store_true", help="Omit byte/token compression stats.")
        pw.add_argument("--stdin", action="store_true", help="Read `cargo --message-format=json` stream from stdin.")
        pw.set_defaults(func=lambda a, _n=name: cmd_cargo_wrap(_n, a))

    # gc
    p_gc = sub.add_parser("gc", help="Inspect and prune stale target/ directories across git worktrees.")
    p_gc.add_argument("--dir", default=".", help="Repository directory (default: .)")
    p_gc.add_argument("--stale-days", type=float, default=3.0, help="Stale age threshold in days (default: 3).")
    p_gc.add_argument("--apply", action="store_true", help="Actually delete stale worktree target/ dirs.")
    p_gc.add_argument(
        "--prune",
        action="store_true",
        help="With --apply, also run `git worktree prune` to drop metadata for missing worktree dirs.",
    )
    p_gc.set_defaults(func=cmd_gc)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args, extras = parser.parse_known_args(raw_argv)
    had_ddash = "--" in raw_argv
    if extras and extras[0] == "--":
        extras = extras[1:]
    if args.command in ("check", "clippy", "test"):
        args.cargo_args = list(extras)
        args.had_ddash = had_ddash
    elif extras:
        parser.error("unrecognized arguments: " + " ".join(extras))
    else:
        args.cargo_args = []
        args.had_ddash = False
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
