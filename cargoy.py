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
from concurrent.futures import ThreadPoolExecutor
import ctypes
import difflib
import errno
import fnmatch
import json
import os
import platform
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

try:
    import fcntl
except ImportError:  # pragma: no cover (Windows)
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover (POSIX)
    msvcrt = None  # type: ignore[assignment]


VERSION = "0.8.0"
SCHEMA_CHECK = "cargoy.check/1"
SCHEMA_DOCTOR = "cargoy.doctor/1"
SCHEMA_GC = "cargoy.gc/1"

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
            d["downstream"] = [{"code": c, "line": ln} for c, ln in self.downstream[:10]]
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


def _find_bundled_rust_lld() -> str | None:
    if not shutil.which("rustc"):
        return None
    rc, out, _ = run_cmd_capture(["rustc", "--print", "sysroot"])
    if rc != 0 or not out.strip():
        return None
    sysroot = Path(out.strip())
    exe = "rust-lld.exe" if sys.platform == "win32" else "rust-lld"
    for hit in sysroot.glob(f"lib/rustlib/*/bin/{exe}"):
        if hit.is_file():
            return str(hit)
    return None


def detect_best_linker(os_key: str, preferred_linker: str | None = None) -> dict[str, Any]:
    """Return platform-adaptive linker recommendation and cargo config lines."""
    pref = (preferred_linker or "auto").strip().lower()

    if os_key == "linux":
        target_cfg = 'target.\'cfg(target_os = "linux")\''
        if pref in ("default", "msvc"):
            return {
                "name": "system default (ld)",
                "available": True,
                "target_cfg": target_cfg,
                "linker": None,
                "rustflags": [],
                "note": "Keeping system default linker (`--linker default`).",
            }
        clang = shutil.which("clang")
        mold = shutil.which("mold")
        lld = shutil.which("lld") or shutil.which("ld.lld")
        if pref == "mold" or (pref == "auto" and mold):
            if clang:
                return {
                    "name": "mold (via clang)",
                    "available": bool(mold),
                    "target_cfg": target_cfg,
                    "linker": "clang",
                    "rustflags": ["-C", "link-arg=-fuse-ld=mold"],
                    "note": "Fastest linker on Linux.",
                }
            return {
                "name": "mold (via gcc)",
                "available": bool(mold),
                "target_cfg": target_cfg,
                "linker": None,
                "rustflags": ["-C", "link-arg=-fuse-ld=mold"],
                "note": "Using mold via default cc driver (install clang if gcc < 12 rejects -fuse-ld=mold).",
            }
        if pref == "lld" or (pref == "auto" and lld and clang):
            return {
                "name": "lld (via clang)" if clang else "lld",
                "available": bool(lld),
                "target_cfg": target_cfg,
                "linker": "clang" if clang else None,
                "rustflags": ["-C", "link-arg=-fuse-ld=lld"],
                "note": "Fast LLVM linker; install mold for even faster incremental links.",
            }
        return {
            "name": "system default (ld)",
            "available": False,
            "target_cfg": target_cfg,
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
    target_cfg = 'target.\'cfg(target_os = "windows")\''
    host = ""
    if shutil.which("rustc"):
        _, out, _ = run_cmd_capture(["rustc", "-vV"])
        for line in out.splitlines():
            if line.startswith("host:"):
                host = line.split(":", 1)[1].strip()
                break
    is_gnu = "gnu" in host
    lld_link = shutil.which("lld-link")
    bundled_rust_lld = _find_bundled_rust_lld()

    if pref in ("default", "msvc"):
        return {
            "name": "MSVC link.exe (default)" if not is_gnu else "windows-gnu default",
            "available": True,
            "target_cfg": target_cfg,
            "linker": None,
            "rustflags": [],
            "note": "Keeping platform default linker (`--linker default`); avoids PDB/debugger quirks on MSVC.",
        }
    if pref == "lld-link":
        return {
            "name": "lld-link",
            "available": bool(lld_link),
            "target_cfg": target_cfg,
            "linker": "lld-link",
            "rustflags": [],
            "note": "Fast LLVM linker on Windows MSVC (`--linker lld-link`).",
        }
    if pref == "rust-lld":
        return {
            "name": "rust-lld",
            "available": bool(shutil.which("rust-lld") or bundled_rust_lld),
            "target_cfg": target_cfg,
            "linker": "rust-lld",
            "rustflags": [],
            "note": "Using rust-lld explicitly (`--linker rust-lld`).",
        }

    if is_gnu:
        return {
            "name": "windows-gnu default (or rust-lld)",
            "available": True,
            "target_cfg": target_cfg,
            "linker": None,
            "rustflags": [],
            "note": "windows-gnu target: keep the GNU linker or pass `--linker rust-lld`; lld-link is MSVC-only.",
        }
    extras: list[str] = []
    if lld_link:
        extras.append("lld-link on PATH")
    if bundled_rust_lld:
        extras.append("bundled rust-lld available")
    extra_str = f" ({'; '.join(extras)})" if extras else ""
    return {
        "name": f"MSVC link.exe{extra_str}",
        "available": True,
        "target_cfg": target_cfg,
        "linker": None,
        "rustflags": [],
        "optional_linker": "lld-link" if lld_link else None,
        "note": (
            "Keeping MSVC link.exe by default (full PDB/debugger compatibility; often comparable to lld-link on incremental links). "
            "Pass `--linker lld-link` if you want to opt into LLVM lld-link."
        ),
    }


def _is_junction(path: Path, st: os.stat_result | None = None) -> bool:
    """Return True if `path` is a Windows NTFS directory junction (mount point)."""
    if sys.platform != "win32":
        return False
    isjunction = getattr(os.path, "isjunction", None)
    if callable(isjunction):
        try:
            return bool(isjunction(path))
        except OSError:
            return False
    try:
        info = st if st is not None else os.lstat(path)
    except OSError:
        return False
    tag = getattr(info, "st_reparse_tag", 0)
    mount_point = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
    return bool(tag == mount_point)


def _is_link_or_junction(path: Path) -> bool:
    """Return True for POSIX/Windows symlinks and Windows NTFS directory junctions."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        pass
    return _is_junction(path)


def _read_link_target(path: Path) -> str:
    try:
        raw = os.readlink(path)
    except OSError:
        return ""
    if sys.platform == "win32" and raw.startswith("\\\\?\\"):
        if raw.startswith("\\\\?\\UNC\\"):
            return "\\\\" + raw[8:]
        return raw[4:]
    return raw


def _unlink_dir_link(path: Path) -> None:
    """Remove a directory symlink or Windows NTFS junction without deleting its target."""
    if sys.platform == "win32":
        try:
            path.rmdir()
            return
        except OSError:
            pass
    path.unlink()


def _win_long_path(path: Path) -> str:
    raw = str(path)
    if sys.platform != "win32" or raw.startswith("\\\\?\\") or len(raw) < 240:
        return raw
    resolved = str(path.resolve())
    if resolved.startswith("\\\\?\\"):
        return resolved
    if resolved.startswith("\\\\"):
        return "\\\\?\\UNC\\" + resolved[2:]
    return "\\\\?\\" + resolved


def run_cmd_capture(cmd: list[str], cwd: Path | None = None) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", f"command not found: {cmd[0]}"


def dir_stats(path: Path) -> tuple[int, float]:
    """Return (total_bytes, latest_mtime) for a real directory tree, never following symlinks/junctions.

    Hardlinked regular files sharing the same (st_dev, st_ino) are counted once.
    """
    if not path.exists() or _is_link_or_junction(path):
        return 0, 0.0
    total = 0
    seen_inodes: set[tuple[int, int]] = set()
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
                    if stat.S_ISDIR(st.st_mode) and _is_junction(Path(entry.path), st):
                        continue
                    if st.st_mtime > latest:
                        latest = st.st_mtime
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(Path(entry.path))
                    elif stat.S_ISREG(st.st_mode):
                        if sys.platform == "win32" and st.st_ino == 0:
                            try:
                                st = os.lstat(entry.path)
                            except OSError:
                                pass
                        if st.st_nlink > 1 and st.st_ino != 0:
                            inode_key = (st.st_dev, st.st_ino)
                            if inode_key in seen_inodes:
                                continue
                            seen_inodes.add(inode_key)
                        total += st.st_size
        except OSError:
            continue
    return total, latest


def dir_stale_scan(path: Path, stale_before: float) -> tuple[bool, int, float]:
    """Check whether a target tree is stale, short-circuiting on the first recent entry.

    Returns (is_stale, total_bytes, latest_mtime). Active trees return as soon as any
    non-symlink/non-junction entry (or the root itself) has mtime >= stale_before, with
    bytes skipped (0). Stale trees are fully walked with hardlink inode deduplication so
    the returned size aligns with disk usage.
    """
    if not path.exists() or _is_link_or_junction(path):
        return False, 0, 0.0
    try:
        root_mtime = path.stat().st_mtime
    except OSError:
        return False, 0, 0.0
    if root_mtime >= stale_before:
        return False, 0, root_mtime
    total = 0
    latest = root_mtime
    seen_inodes: set[tuple[int, int]] = set()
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
                    if stat.S_ISDIR(st.st_mode) and _is_junction(Path(entry.path), st):
                        continue
                    if st.st_mtime >= stale_before:
                        return False, 0, st.st_mtime
                    if st.st_mtime > latest:
                        latest = st.st_mtime
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(Path(entry.path))
                    elif stat.S_ISREG(st.st_mode):
                        if sys.platform == "win32" and st.st_ino == 0:
                            try:
                                st = os.lstat(entry.path)
                            except OSError:
                                pass
                        if st.st_nlink > 1 and st.st_ino != 0:
                            inode_key = (st.st_dev, st.st_ino)
                            if inode_key in seen_inodes:
                                continue
                            seen_inodes.add(inode_key)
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
    config [build].incremental -> explicit Cargo.toml [profile.dev].incremental ->
    config-chain [profile.dev].incremental -> implicit dev default.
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
    for src in chain:
        build = src.data.get("build")
        if isinstance(build, dict) and isinstance(build.get("incremental"), bool):
            return ("1" if build["incremental"] else "0"), f"{src.path} [build].incremental"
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


def _effective_crates_mirror(chain: list[CargoConfigSource]) -> tuple[str, str, str] | None:
    """Return (source_name, registry_url, config_path) if crates-io is replaced by an HTTP/HTTPS mirror."""
    replace_with = ""
    replace_src = ""
    for src in chain:
        source_tbl = src.data.get("source")
        if not isinstance(source_tbl, dict):
            continue
        cio = source_tbl.get("crates-io")
        if isinstance(cio, dict) and isinstance(cio.get("replace-with"), str) and cio["replace-with"].strip():
            replace_with = cio["replace-with"].strip()
            replace_src = str(src.path)
            break
    if not replace_with:
        return None
    for src in chain:
        source_tbl = src.data.get("source")
        if not isinstance(source_tbl, dict):
            continue
        mirror_tbl = source_tbl.get(replace_with)
        if isinstance(mirror_tbl, dict) and isinstance(mirror_tbl.get("registry"), str):
            raw_url = mirror_tbl["registry"].strip()
            if raw_url:
                return replace_with, raw_url, str(src.path or replace_src)
    return None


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


_SKIP_SCAN_DIRS = frozenset({"target", "node_modules", "build", "dist", "venv", ".venv", "__pycache__"})


def _find_current_worktree_root(cwd: Path, worktrees: list[dict[str, str]]) -> Path | None:
    resolved_cwd = cwd.resolve()
    matches: list[Path] = []
    for wt in worktrees:
        raw = wt.get("path")
        if not raw:
            continue
        wt_path = Path(raw).resolve()
        if resolved_cwd == wt_path or resolved_cwd.is_relative_to(wt_path):
            matches.append(wt_path)
    return max(matches, key=lambda p: len(p.parts)) if matches else None


def _manifest_has_workspace(manifest: Path) -> bool:
    data = _load_toml(manifest)
    return isinstance(data.get("workspace"), dict)


def _discover_cargo_root(cwd: Path, repo_root: Path | None = None) -> Path:
    """Locate the effective Cargo workspace root from `cwd`.

    Handles running cargoy from a Tauri/monorepo root (e.g. `src-tauri/Cargo.toml`)
    or from inside a workspace member directory.
    """
    cwd = cwd.resolve()
    bound = repo_root.resolve() if repo_root is not None else None
    in_repo = bound is not None and (cwd == bound or cwd.is_relative_to(bound))

    if (cwd / "Cargo.toml").is_file():
        if in_repo and bound is not None and cwd != bound:
            cur = cwd.parent
            while True:
                manifest = cur / "Cargo.toml"
                if manifest.is_file() and _manifest_has_workspace(manifest):
                    return cur
                if cur == bound or cur == cur.parent:
                    break
                cur = cur.parent
        return cwd

    if in_repo and bound is not None:
        nearest: Path | None = None
        cur = cwd.parent
        while cur == bound or cur.is_relative_to(bound):
            manifest = cur / "Cargo.toml"
            if manifest.is_file():
                if _manifest_has_workspace(manifest):
                    return cur
                if nearest is None:
                    nearest = cur
            if cur == bound or cur == cur.parent:
                break
            cur = cur.parent
        if nearest is not None:
            return nearest

    children: list[Path] = []
    try:
        with os.scandir(cwd) as it:
            for entry in it:
                name = entry.name
                if name.startswith(".") or name in _SKIP_SCAN_DIRS:
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                child = Path(entry.path)
                if (child / "Cargo.toml").is_file():
                    children.append(child)
    except OSError:
        return cwd

    if len(children) == 1:
        return children[0]
    if len(children) > 1:
        ws_children = [c for c in children if _manifest_has_workspace(c / "Cargo.toml")]
        if len(ws_children) == 1:
            return ws_children[0]
        for c in children:
            if c.name == "src-tauri":
                return c
    return cwd


def _worktree_target_path(wt_path: Path, cargo_rel: Path) -> Path:
    if cargo_rel != Path("."):
        candidate = wt_path / cargo_rel / "target"
        if _is_link_or_junction(candidate) or candidate.exists():
            return candidate
        fallback = wt_path / "target"
        if _is_link_or_junction(fallback) or fallback.exists():
            return fallback
        return candidate
    return wt_path / "target"


def _inspect_target_path(t_dir: Path) -> dict[str, Any]:
    """Inspect a `target/` path without letting `exists()` hide broken symlinks or Windows junctions."""
    is_sym = False
    try:
        is_sym = t_dir.is_symlink()
    except OSError:
        is_sym = False
    is_junc = False if is_sym else _is_junction(t_dir)
    if is_sym or is_junc:
        raw_link = _read_link_target(t_dir)
        if raw_link:
            raw_path = Path(raw_link)
            resolved = raw_path.resolve(strict=False) if raw_path.is_absolute() else (t_dir.parent / raw_path).resolve(strict=False)
        else:
            resolved = t_dir.resolve(strict=False)
        exists = t_dir.exists()
        return {
            "present": True,
            "is_symlink": True,
            "is_junction": is_junc,
            "link_kind": "junction" if is_junc else "symlink",
            "broken": not exists,
            "resolved": resolved,
            "raw_link": raw_link,
        }
    if t_dir.exists():
        return {
            "present": True,
            "is_symlink": False,
            "is_junction": False,
            "link_kind": None,
            "broken": False,
            "resolved": t_dir.resolve(),
            "raw_link": "",
        }
    return {
        "present": False,
        "is_symlink": False,
        "is_junction": False,
        "link_kind": None,
        "broken": False,
        "resolved": None,
        "raw_link": "",
    }


def _user_config_path() -> Path | None:
    if "CARGOY_CONFIG" in os.environ:
        raw = os.environ["CARGOY_CONFIG"].strip()
        if not raw or raw.lower() == "none":
            return None
        return Path(raw).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    primary = base / "cargoy" / "config.toml"
    if primary.is_file() or sys.platform != "win32":
        return primary
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        win_fallback = Path(appdata) / "cargoy" / "config.toml"
        if win_fallback.is_file():
            return win_fallback
    return primary


def _load_user_config() -> dict[str, Any]:
    """Load optional user defaults from `~/.config/cargoy/config.toml` (or `$CARGOY_CONFIG`)."""
    defaults: dict[str, Any] = {
        "follow_symlinks_under": [],
        "scan_roots": [],
        "stale_days": None,
        "ignore_advisories": set(),
    }
    cfg_path = _user_config_path()
    if cfg_path is None or not cfg_path.is_file():
        return defaults
    data = _load_toml(cfg_path)
    if not data:
        return defaults

    gc_tbl = data.get("gc") if isinstance(data.get("gc"), dict) else {}
    doc_tbl = data.get("doctor") if isinstance(data.get("doctor"), dict) else {}

    raw_follow = gc_tbl.get("follow_symlinks_under")
    if raw_follow is None:
        raw_follow = data.get("follow_symlinks_under")
    if isinstance(raw_follow, list):
        defaults["follow_symlinks_under"] = [s.strip() for s in raw_follow if isinstance(s, str) and s.strip()]

    raw_scan = gc_tbl.get("scan_roots")
    if raw_scan is None:
        raw_scan = data.get("scan_roots")
    if isinstance(raw_scan, list):
        defaults["scan_roots"] = [s.strip() for s in raw_scan if isinstance(s, str) and s.strip()]

    raw_stale = gc_tbl.get("stale_days")
    if raw_stale is None:
        raw_stale = data.get("stale_days")
    if isinstance(raw_stale, (int, float)) and not isinstance(raw_stale, bool) and raw_stale > 0:
        defaults["stale_days"] = float(raw_stale)

    raw_ignore = doc_tbl.get("ignore_advisories")
    if raw_ignore is None:
        raw_ignore = data.get("ignore_advisories")
    if isinstance(raw_ignore, list):
        defaults["ignore_advisories"] = {
            s.strip().lower() for s in raw_ignore if isinstance(s, str) and s.strip()
        }
    return defaults


def _merge_allowed_symlink_roots(cli_roots: list[str] | None, user_cfg: dict[str, Any]) -> list[Path]:
    raw_items: list[str] = []
    if cli_roots:
        raw_items.extend(cli_roots)
    env_raw = os.environ.get("CARGOY_FOLLOW_SYMLINKS_UNDER", "").strip()
    if env_raw:
        raw_items.extend(part.strip() for part in env_raw.split(os.pathsep) if part.strip())
    raw_items.extend(user_cfg.get("follow_symlinks_under") or [])

    resolved: list[Path] = []
    seen: set[Path] = set()
    for item in raw_items:
        p = Path(item).expanduser().resolve()
        if p not in seen:
            seen.add(p)
            resolved.append(p)
    return resolved


def _is_under_allowed_roots(path: Path, allowed_roots: list[Path]) -> bool:
    return any(path.is_relative_to(root) and path != root for root in allowed_roots)


def _probe_sccache_stats(sccache_bin: str, timeout: float | None = None) -> dict[str, Any]:
    """Query `sccache --show-stats --stats-format json` with a bounded timeout."""
    effective_timeout = timeout if timeout is not None else (4.0 if sys.platform == "win32" else 2.0)
    try:
        proc = subprocess.run(
            [sccache_bin, "--show-stats", "--stats-format", "json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=effective_timeout,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "timeout": True, "error": f"timed out after {effective_timeout:g}s"}
    except OSError as exc:
        return {"ok": False, "timeout": False, "error": str(exc)}

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        low = err.lower()
        if "--stats-format" in low or "unexpected argument" in low:
            return {"ok": False, "unsupported": True}
        first = err.splitlines()[0].strip() if err else f"exit {proc.returncode}"
        return {"ok": False, "timeout": False, "error": first}

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return {"ok": False, "timeout": False, "error": f"invalid JSON: {exc}"}

    if not isinstance(payload, dict):
        return {"ok": False, "timeout": False, "error": "unexpected stats payload"}

    stats = payload.get("stats") if isinstance(payload.get("stats"), dict) else {}

    def _sum_counts(val: Any) -> int:
        if isinstance(val, int):
            return val
        if isinstance(val, dict):
            counts = val.get("counts")
            if isinstance(counts, dict):
                return sum(int(v) for v in counts.values() if isinstance(v, int))
        return 0

    raw_levels = stats.get("multi_level") if isinstance(stats.get("multi_level"), list) else []
    levels: list[dict[str, Any]] = []
    for lv in raw_levels:
        if not isinstance(lv, dict):
            continue
        levels.append(
            {
                "name": str(lv.get("name") or "level"),
                "location": str(lv.get("location") or ""),
                "hits": int(lv.get("hits") or 0),
                "misses": int(lv.get("misses") or 0),
                "write_failures": int(lv.get("write_failures") or 0),
            }
        )

    raw_not_cached = stats.get("not_cached")
    not_cached: dict[str, int] = {}
    if isinstance(raw_not_cached, dict):
        for k, v in raw_not_cached.items():
            if isinstance(v, int) and v > 0:
                not_cached[str(k)] = v

    raw_basedirs = payload.get("basedirs")
    basedirs = [str(b) for b in raw_basedirs] if isinstance(raw_basedirs, list) else []

    cache_size = payload.get("cache_size")
    max_cache_size = payload.get("max_cache_size")
    version = str(payload.get("version") or "")
    return {
        "ok": True,
        "version": version,
        "location": str(payload.get("cache_location") or "unknown"),
        "cache_size": cache_size if isinstance(cache_size, int) else None,
        "max_cache_size": max_cache_size if isinstance(max_cache_size, int) else None,
        "hits": _sum_counts(stats.get("cache_hits")),
        "misses": _sum_counts(stats.get("cache_misses")),
        "direct_hits": _sum_counts(stats.get("direct_cache_hits")),
        "direct_misses": _sum_counts(stats.get("direct_cache_misses")),
        "non_cacheable_compilations": int(stats.get("non_cacheable_compilations") or 0),
        "not_cached": not_cached,
        "basedirs": basedirs,
        "timeouts": int(stats.get("cache_timeouts") or 0),
        "read_errors": int(stats.get("cache_read_errors") or 0),
        "write_errors": int(stats.get("cache_write_errors") or 0),
        "cache_errors": _sum_counts(stats.get("cache_errors")),
        "levels": levels,
    }


def _probe_endpoint_tcp(url: str, timeout: float = 0.8) -> tuple[bool, str]:
    """Check TCP reachability for an HTTP/HTTPS endpoint URL (e.g. SCCACHE_ENDPOINT)."""
    raw = url.strip()
    if not raw:
        return False, "empty endpoint"
    parsed = urllib.parse.urlparse(raw if "://" in raw else f"http://{raw}")
    host = parsed.hostname
    port = parsed.port
    if port is None:
        if parsed.scheme == "https":
            port = 443
        elif parsed.scheme == "http":
            port = 80
    if not host or port is None:
        return False, f"invalid endpoint URL `{raw}`"
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, ""
    except OSError as exc:
        msg = str(exc).strip() or exc.__class__.__name__
        return False, f"{host}:{port} unreachable ({msg})"


def _extract_local_disk_cache_path(levels: list[dict[str, Any]], fallback_location: str) -> Path | None:
    """Extract local disk cache directory from sccache stats locations or SCCACHE_DIR."""
    candidates = [str(lv.get("location") or "") for lv in levels] + [fallback_location]
    for loc in candidates:
        m = re.search(r'Local disk:\s*"([^"]+)"', loc)
        if m:
            return Path(m.group(1)).expanduser()
        m2 = re.search(r"Local disk:\s*(\S+)", loc)
        if m2:
            return Path(m2.group(1).strip('",')).expanduser()
    env_dir = os.environ.get("SCCACHE_DIR", "").strip()
    if env_dir and (
        "disk" in fallback_location.lower()
        or any("disk" in str(lv.get("name") or "").lower() for lv in levels)
    ):
        return Path(env_dir).expanduser()
    return None


def _detect_tool_shim(bin_path: str | None) -> str | None:
    """Return shim manager name (e.g. `mise`, `asdf`, `vfox`, `scoop`) if bin_path resolves through a shim."""
    if not bin_path:
        return None
    p = Path(bin_path)
    managers = ("mise", "asdf", "rtx", "vfox", "scoop")
    parts_low = [part.lower() for part in re.split(r"[/\\]+", bin_path) if part]
    if "shims" in parts_low:
        idx = parts_low.index("shims")
        for part in reversed(parts_low[:idx]):
            for mgr in managers:
                if mgr in part:
                    return mgr
        return "shim"
    try:
        if p.is_symlink():
            target_name = Path(os.readlink(p)).name.lower()
            if target_name in managers:
                return target_name
    except OSError:
        pass
    return None


def _windows_volume_fs(path: Path) -> str | None:
    """Return Windows filesystem name (e.g. 'NTFS', 'ReFS') for `path`'s drive."""
    if sys.platform != "win32":
        return None
    try:
        anchor = path.resolve().anchor
        if not anchor:
            return None
        fs_buf = ctypes.create_unicode_buffer(256)
        ok = ctypes.windll.kernel32.GetVolumeInformationW(  # type: ignore[attr-defined]
            ctypes.c_wchar_p(anchor),
            None,
            0,
            None,
            None,
            None,
            fs_buf,
            len(fs_buf),
        )
        return fs_buf.value if ok and fs_buf.value else None
    except Exception:
        return None


def _windows_long_paths_enabled() -> bool | None:
    """Read Windows HKLM LongPathsEnabled registry flag (read-only, no admin required)."""
    if sys.platform != "win32":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\FileSystem",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "LongPathsEnabled")
            return bool(val)
    except OSError:
        return None


def _check_rustup_default_toolchain() -> tuple[str, Path] | None:
    """Return (default_toolchain, settings_path) if rustup's configured default is not installed."""
    rustup_home = Path(os.environ.get("RUSTUP_HOME") or (Path.home() / ".rustup"))
    settings_path = rustup_home / "settings.toml"
    if not settings_path.is_file():
        return None
    data = _load_toml(settings_path)
    default_tc = data.get("default_toolchain")
    if not isinstance(default_tc, str) or not default_tc.strip():
        return None
    default_tc = default_tc.strip()
    tc_dir = rustup_home / "toolchains" / default_tc
    if tc_dir.is_dir():
        return None
    return default_tc, settings_path


def _sccache_s3_credentials_missing(location: str, levels: list[dict[str, Any]] | None = None) -> bool:
    """Return True if sccache targets S3 without any obvious AWS credentials configured."""
    loc_low = location.lower()
    level_has_s3 = any(
        "s3" in str(lv.get("name") or "").lower() or "s3" in str(lv.get("location") or "").lower()
        for lv in (levels or [])
    )
    uses_s3 = loc_low.startswith("s3") or level_has_s3
    if not uses_s3:
        return False
    no_creds = os.environ.get("SCCACHE_S3_NO_CREDENTIALS", "").strip().lower()
    if no_creds in ("1", "true", "yes"):
        return False
    cred_envs = (
        "AWS_ACCESS_KEY_ID",
        "AWS_PROFILE",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    )
    if any(os.environ.get(k, "").strip() for k in cred_envs):
        return False
    if (Path.home() / ".aws" / "credentials").is_file():
        return False
    return True


def _is_full_or_unset_debug(val: Any) -> bool:
    """Return True if a Cargo profile `debug` value is unset or full debug info."""
    if val is None:
        return True
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val >= 2
    if isinstance(val, str):
        return val.strip().lower() in ("full", "2", "true")
    return False


def _audit_dev_profile(
    cargo_root: Path,
    uses_sccache: bool,
    chain: list[CargoConfigSource] | None = None,
    *,
    inc_on: bool = False,
) -> list[tuple[str, str]]:
    """Audit stale `target/debug/incremental` under sccache and unoptimized `[profile.dev]` defaults."""
    notes: list[tuple[str, str]] = []
    if uses_sccache and not inc_on:
        inc_dir = cargo_root / "target" / "debug" / "incremental"
        if inc_dir.is_dir() and not _is_link_or_junction(inc_dir):
            has_entries = False
            try:
                with os.scandir(inc_dir) as it:
                    has_entries = any(True for _ in it)
            except OSError:
                has_entries = False
            if has_entries:
                notes.append(
                    (
                        "stale-incremental",
                        "stale `target/debug/incremental/` exists while sccache is active (unused artifacts occupying disk); "
                        "remove that directory (or run `cargoy gc --sweep-incremental --apply`) to reclaim space without invalidating the rest of `target/`.",
                    )
                )

    manifest = cargo_root / "Cargo.toml"
    if manifest.is_file() and (_manifest_has_workspace(manifest) or (cargo_root / "target").is_dir()):
        m = _load_toml(manifest)
        prof = m.get("profile") if isinstance(m.get("profile"), dict) else {}
        dev = prof.get("dev") if isinstance(prof.get("dev"), dict) else {}
        pkg_tbl = dev.get("package") if isinstance(dev.get("package"), dict) else {}
        pkg_star = pkg_tbl.get("*")
        debug_val = dev.get("debug")
        if debug_val is None and chain:
            for src in chain:
                c_prof = src.data.get("profile") if isinstance(src.data.get("profile"), dict) else {}
                c_dev = c_prof.get("dev") if isinstance(c_prof.get("dev"), dict) else {}
                if "debug" in c_dev:
                    debug_val = c_dev["debug"]
                    break
        has_pkg_star = isinstance(pkg_star, dict) and bool(pkg_star)
        if _is_full_or_unset_debug(debug_val) and not has_pkg_star:
            notes.append(
                (
                    "dev-profile",
                    'Cargo.toml lacks `[profile.dev]` size/speed tuning (`debug = "line-tables-only"` and '
                    '`[profile.dev.package."*"]` `debug = false, opt-level = 2`); adding them often cuts `target/` '
                    "size by 50-70% and speeds up tests.",
                )
            )
        elif has_pkg_star and _is_full_or_unset_debug(pkg_star.get("debug")):
            notes.append(
                (
                    "dev-profile",
                    'Cargo.toml `[profile.dev.package."*"]` leaves `debug` enabled; setting `debug = false` '
                    "cuts dependency artifact size in `target/` without losing local crate line tables.",
                )
            )
    return notes


def _guide_drift_files(root: Path, cwd: Path) -> list[str]:
    """Return agent guide files under `root` whose managed cargoy block is outdated."""
    drifted: list[str] = []
    for rel in AGENT_GUIDE_FILES:
        p = root / rel
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if SETUP_START in text and _upsert_guide_block(text) != text:
            drifted.append(_disp_path(p, cwd))
    return drifted


def _resolve_wrapper_path(wrapper: str) -> str | None:
    p = Path(wrapper)
    if p.is_absolute() or os.sep in wrapper:
        return str(p) if p.exists() else None
    return shutil.which(wrapper)


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


def cmd_doctor(args: argparse.Namespace) -> int:
    cwd = Path(args.dir).resolve()
    os_key, arch = detect_platform()
    linker = detect_best_linker(os_key)
    show_sizes = bool(getattr(args, "sizes", False))
    out_fmt = getattr(args, "format", "text")
    is_json = out_fmt == "json"
    user_cfg = _load_user_config()
    ignored_adv: set[str] = set(user_cfg.get("ignore_advisories") or set())

    def _say(line: str) -> None:
        if not is_json:
            print(line)

    rustc = shutil.which("rustc")
    cargo = shutil.which("cargo")
    rustup = shutil.which("rustup")
    nextest = shutil.which("cargo-nextest")
    sccache = shutil.which("sccache")

    with ThreadPoolExecutor(max_workers=4) as pool:
        rustc_fut = pool.submit(run_cmd_capture, ["rustc", "--version"]) if rustc else None
        worktrees = get_git_worktrees(cwd)
        cur_wt_root = _find_current_worktree_root(cwd, worktrees)
        cargo_root = _discover_cargo_root(cwd, cur_wt_root)
        cargo_rel = (
            cargo_root.relative_to(cur_wt_root)
            if cur_wt_root is not None and cargo_root.is_relative_to(cur_wt_root)
            else Path(".")
        )

        chain = cargo_config_chain(cargo_root)
        wrapper, wrapper_src = _effective_rustc_wrapper(chain)
        ws_wrapper, ws_wrapper_src = _effective_workspace_wrapper(chain)
        inc_val, inc_src = _effective_incremental(chain, cargo_root)
        target_dir, target_src = _effective_target_dir(chain)
        mirror_info = _effective_crates_mirror(chain)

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
        inc_from_env = inc_src == "env CARGO_INCREMENTAL" or inc_src.endswith("[env]")

        missing_reported: set[str] = set()
        active_sccache_bin: str | None = None
        pre_conflicts: list[str] = []
        pre_advisories: list[tuple[str, str]] = []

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

        hybrid_noted = False
        for w, w_src, kind in sccache_wrappers:
            resolved_bin = _resolve_wrapper_path(w)
            if not resolved_bin:
                if w not in missing_reported:
                    missing_reported.add(w)
                    pre_conflicts.append(
                        f"WRAPPER MISSING: {kind} is `{w}` ({_fmt_src(w_src)}) but the binary was not found. "
                        "Install sccache or disable the wrapper (`cargoy init --profile local-fast --write`)."
                    )
            elif active_sccache_bin is None:
                active_sccache_bin = resolved_bin
            if inc_on:
                if inc_from_env:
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
                    pre_conflicts.append(
                        f"CONFLICT: sccache wrapper `{w}` ({kind}, {_fmt_src(w_src)}) with incremental enabled "
                        f"(value {inc_val} from {_fmt_src(inc_src)}). sccache refuses incremental builds "
                        f"(exit 101, zero compiler diagnostics). {hint}"
                    )
                elif not hybrid_noted:
                    hybrid_noted = True
                    pre_advisories.append(
                        (
                            "sccache-hybrid-incremental",
                            f"sccache (`{w}`) is paired with `{_fmt_src(inc_src)} = true` (hybrid mode: "
                            "dependency crates are cached by sccache while workspace crates compile incrementally via rustc). "
                            "Older sccache versions may reject incremental flags; set `CARGO_INCREMENTAL=0` (or use `multi-worktree`) "
                            "if you also want workspace crates cached across worktrees.",
                        )
                    )

        net_offline = os.environ.get("CARGO_NET_OFFLINE", "").strip().lower() in ("1", "true", "yes")
        sccache_endpoint = os.environ.get("SCCACHE_ENDPOINT", "").strip()
        mirror_probe_url = ""
        if mirror_info is not None:
            raw_m_url = mirror_info[1]
            cand_url = raw_m_url[len("sparse+") :] if raw_m_url.startswith("sparse+") else raw_m_url
            if cand_url.startswith(("http://", "https://")) and not net_offline:
                mirror_probe_url = cand_url

        sccache_fut = (
            pool.submit(_probe_sccache_stats, active_sccache_bin)
            if uses_sccache and active_sccache_bin
            else None
        )
        mirror_fut = pool.submit(_probe_endpoint_tcp, mirror_probe_url) if mirror_probe_url else None
        ep_fut = (
            pool.submit(_probe_endpoint_tcp, sccache_endpoint)
            if uses_sccache and active_sccache_bin and sccache_endpoint
            else None
        )

        rustc_ver = "missing"
        if rustc_fut is not None:
            _, out, _ = rustc_fut.result()
            rustc_ver = out.strip() or "installed"
        mirror_probe_res = mirror_fut.result() if mirror_fut is not None else None
        sccache_probe_res = sccache_fut.result() if sccache_fut is not None else None
        ep_probe_res = ep_fut.result() if ep_fut is not None else None

    workspace_disp = _disp_path(cargo_root / "Cargo.toml", cwd) if cargo_root != cwd else None
    _say(f"[cargoy doctor] platform={os_key}/{arch}")
    _say(f"  rustc      : {rustc_ver}")
    _say(f"  cargo      : {'ok' if cargo else 'missing'}")
    if workspace_disp:
        _say(f"  workspace  : {workspace_disp}")
    _say(f"  sccache    : {sccache or 'not installed'}")
    _say(f"  linker     : {linker['name']} ({linker['note']})")
    _say(f"  wrapper    : {wrapper or '(disabled)'} <- {_fmt_src(wrapper_src)}")
    if ws_wrapper:
        _say(f"  ws-wrapper : {ws_wrapper} <- {_fmt_src(ws_wrapper_src)}")
    inc_show = inc_val if inc_val else "unset (implicit dev incremental)"
    _say(f"  incremental: {inc_show} <- {_fmt_src(inc_src)}")
    if target_dir:
        _say(f"  target-dir : {target_dir} <- {_fmt_src(target_src)}")

    conflicts: list[str] = list(pre_conflicts)
    advisories: list[tuple[str, str]] = list(pre_advisories)
    size_cache: dict[Path, int] = {}

    mirror_json: dict[str, Any] | None = None
    if mirror_info is not None:
        m_name, m_url, m_src = mirror_info
        m_reachable: bool | None = None
        m_err = ""
        if mirror_probe_res is not None:
            m_reachable, m_err = mirror_probe_res
        status_note = ""
        if net_offline:
            status_note = " [offline mode]"
        elif m_reachable is True:
            status_note = " [reachable]"
        elif m_reachable is False:
            status_note = f" [unreachable: {m_err}]"
            advisories.append(
                (
                    "crates-mirror",
                    f"configured crates.io mirror `{m_name}` ({m_url}) is unreachable ({m_err}); "
                    "pass `CARGO_NET_OFFLINE=true` to build from local cache.",
                )
            )
        _say(f"  mirror     : {m_name} ({m_url}){status_note} <- {_fmt_src(m_src)}")
        mirror_json = {
            "name": m_name,
            "registry": m_url,
            "source": _fmt_src(m_src),
            "reachable": m_reachable,
        }

    win_json: dict[str, Any] | None = None
    if os_key == "windows":
        fs_name = _windows_volume_fs(cargo_root)
        long_paths = _windows_long_paths_enabled()
        if fs_name:
            if fs_name.upper() == "REFS":
                _say(f"  fs         : {fs_name} (Dev Drive capable)")
            else:
                _say(
                    f"  fs         : {fs_name} (tip: a ReFS Dev Drive or Defender exclusions for target/ & CARGO_HOME cut build I/O)"
                )
        if long_paths is not None:
            _say(f"  long-paths : {'enabled' if long_paths else 'disabled (HKLM LongPathsEnabled=0)'}")
            if not long_paths and len(str(cargo_root)) >= 120:
                advisories.append(
                    (
                        "windows-long-paths",
                        "Windows LongPathsEnabled is 0 and this workspace path is deep; enable LongPathsEnabled=1 "
                        "to prevent MAX_PATH (260-char) build/gc failures.",
                    )
                )
        win_json = {
            "filesystem": fs_name,
            "dev_drive_capable": bool(fs_name and fs_name.upper() == "REFS"),
            "long_paths_enabled": long_paths,
        }

    def _cached_size(path: Path) -> int:
        if path not in size_cache:
            size_cache[path] = dir_stats(path)[0]
        return size_cache[path]

    cur_target = cargo_root / "target"
    cur_target_info = _inspect_target_path(cur_target)
    cur_target_size: int | None = None
    if cur_target_info["is_symlink"]:
        link_word = cur_target_info.get("link_kind") or "symlink"
        if cur_target_info["broken"]:
            _say(f"  target     : BROKEN {link_word} -> {cur_target_info['resolved']}")
            conflicts.append(
                f"BROKEN TARGET SYMLINK: {_disp_path(cur_target, cwd)} ({link_word}) -> `{cur_target_info['resolved']}` "
                "does not exist; external volume may be unmounted or target dir deleted."
            )
        else:
            if show_sizes:
                cur_target_size = _cached_size(cur_target_info["resolved"])
                sz_suffix = f" ({fmt_bytes(cur_target_size)})"
            else:
                sz_suffix = ""
            _say(f"  target     : {link_word} -> {cur_target_info['resolved']}{sz_suffix}")

    sccache_json: dict[str, Any] | None = None
    if uses_sccache and active_sccache_bin and sccache_probe_res is not None:
        probe = sccache_probe_res
        if probe.get("ok"):
            hits = int(probe["hits"])
            misses = int(probe["misses"])
            total = hits + misses
            hit_rate = round(hits / total * 100.0, 1) if total else None
            rate = f"{hit_rate:.1f}%" if hit_rate is not None else "-"
            levels = probe.get("levels") or []
            levels_str = ""
            if levels:
                parts = [f"{lv['name']}: {lv['hits']}/{lv['hits'] + lv['misses']}" for lv in levels]
                levels_str = f" [{', '.join(parts)}]"
            max_sz = probe.get("max_cache_size")
            used_bytes = probe.get("cache_size")
            if used_bytes is None:
                local_disk_dir = _extract_local_disk_cache_path(levels, probe.get("location", ""))
                if local_disk_dir is not None and local_disk_dir.is_dir() and not _is_link_or_junction(local_disk_dir):
                    used_bytes = _cached_size(local_disk_dir)
            cap_str = ""
            if used_bytes is not None and max_sz and max_sz > 0:
                cap_pct = used_bytes / max_sz * 100.0
                cap_str = f" | L0={fmt_bytes(used_bytes)}/{fmt_bytes(max_sz)} ({cap_pct:.1f}%)"
                if used_bytes / max_sz >= 0.90:
                    advisories.append(
                        (
                            "sccache-capacity",
                            f"sccache local disk cache is at {cap_pct:.1f}% capacity "
                            f"({fmt_bytes(used_bytes)} / {fmt_bytes(max_sz)}); eviction will accelerate soon. "
                            "Raise `SCCACHE_CACHE_SIZE` or clean old cache entries.",
                        )
                    )
            elif max_sz and max_sz > 0:
                cap_str = f" | max={fmt_bytes(max_sz)}"
            non_cacheable = int(probe.get("non_cacheable_compilations") or 0)
            not_cached = probe.get("not_cached") if isinstance(probe.get("not_cached"), dict) else {}
            nc_str = ""
            if non_cacheable > 0:
                top_reasons = sorted(not_cached.items(), key=lambda kv: -kv[1])[:3]
                reason_str = (
                    " (" + ", ".join(f"{k}: {v}" for k, v in top_reasons) + ")" if top_reasons else ""
                )
                nc_str = f" | non-cacheable={non_cacheable}{reason_str}"
            ver_str = f" (v{probe['version']})" if probe.get("version") else ""
            _say(f"  sccache-cfg: {probe['location']}{ver_str}{levels_str} | hits={hits}/{total} ({rate}){cap_str}{nc_str}")
            issues: list[str] = []
            for label, key in (
                ("timeouts", "timeouts"),
                ("read_errors", "read_errors"),
                ("write_errors", "write_errors"),
                ("cache_errors", "cache_errors"),
            ):
                val = int(probe.get(key) or 0)
                if val > 0:
                    issues.append(f"{label}={val}")
            for lv in levels:
                if lv.get("write_failures", 0) > 0:
                    issues.append(f"{lv['name']} write_failures={lv['write_failures']}")
            if issues:
                advisories.append(
                    (
                        "sccache-health",
                        f"sccache reported cache issues ({', '.join(issues)}); check local cache disk or remote "
                        "backend (e.g. `SCCACHE_ENDPOINT`).",
                    )
                )
            if len(levels) >= 2:
                for lv in levels[1:]:
                    lv_hits = int(lv.get("hits") or 0)
                    lv_misses = int(lv.get("misses") or 0)
                    if lv_hits == 0 and lv_misses >= 20:
                        advisories.append(
                            (
                                "sccache-l1-zero-hit",
                                f"sccache remote level `{lv['name']}` had 0 hits across {lv_misses} misses; "
                                "check remote bucket prefix, `SCCACHE_MULTILEVEL_CHAIN` ordering, or cross-machine rustc/flag consistency.",
                            )
                        )
            if _sccache_s3_credentials_missing(probe["location"], levels):
                advisories.append(
                    (
                        "sccache-credentials",
                        "sccache targets an S3 backend but no AWS credentials were detected "
                        "(AWS_ACCESS_KEY_ID / AWS_PROFILE / ~/.aws/credentials; set `SCCACHE_S3_NO_CREDENTIALS=true` if public/anonymous).",
                    )
                )
            sccache_json = {
                "bin": active_sccache_bin,
                "version": probe.get("version") or None,
                "location": probe["location"],
                "hits": hits,
                "misses": misses,
                "total": total,
                "hit_rate_pct": hit_rate,
                "cache_size_bytes": used_bytes,
                "max_cache_size_bytes": max_sz,
                "non_cacheable_compilations": non_cacheable,
                "not_cached": not_cached,
                "basedirs": probe.get("basedirs") or [],
                "timeouts": int(probe.get("timeouts") or 0),
                "read_errors": int(probe.get("read_errors") or 0),
                "write_errors": int(probe.get("write_errors") or 0),
                "cache_errors": int(probe.get("cache_errors") or 0),
                "levels": levels,
            }
        elif not probe.get("unsupported"):
            advisories.append(
                (
                    "sccache-health",
                    f"sccache health check failed ({probe.get('error', 'unknown error')}); "
                    "daemon or remote backend (e.g. S3) may be unreachable.",
                )
            )
            sccache_json = {"bin": active_sccache_bin, "error": probe.get("error", "unknown error")}

        if sccache_endpoint and ep_probe_res is not None:
            ep_ok, ep_err = ep_probe_res
            if sccache_json is None:
                sccache_json = {"bin": active_sccache_bin}
            sccache_json["endpoint"] = sccache_endpoint
            sccache_json["endpoint_reachable"] = ep_ok
            if not ep_ok:
                advisories.append(
                    (
                        "sccache-endpoint",
                        f"sccache remote endpoint `{sccache_endpoint}` is unreachable ({ep_err}); "
                        "remote cache misses/timeouts may slow builds.",
                    )
                )

    shims: list[str] = []
    shim_candidates: list[tuple[str, str | None]] = [
        ("rustc", rustc),
        ("cargo", cargo),
        ("cargo-nextest", nextest),
    ]
    if uses_sccache and active_sccache_bin:
        shim_candidates.append(("sccache", active_sccache_bin))
    has_scoop_sccache = False
    for tool_name, tool_path in shim_candidates:
        shim_mgr = _detect_tool_shim(tool_path)
        if shim_mgr:
            shims.append(f"{tool_name} ({shim_mgr}: {tool_path})")
            if tool_name == "sccache" and shim_mgr == "scoop":
                has_scoop_sccache = True
    if shims:
        if os_key == "windows":
            path_hint = (
                "put `%USERPROFILE%\\.cargo\\bin` (and `scoop\\apps\\sccache\\current` ahead of `scoop\\shims`) "
                "ahead of shims in PATH to avoid per-crate CreateProcess overhead"
                if has_scoop_sccache
                else "put `%USERPROFILE%\\.cargo\\bin` ahead of shims in PATH if unwanted"
            )
        else:
            path_hint = "put `$CARGO_HOME/bin` ahead of shims in PATH if unwanted"
        advisories.append(
            (
                "shim",
                "Toolchain binary resolves through a version-manager shim (" + ", ".join(shims) + "), "
                f"adding per-invocation shim startup overhead; {path_hint}.",
            )
        )

    if rustup:
        missing_default = _check_rustup_default_toolchain()
        if missing_default is not None:
            tc_name, tc_settings = missing_default
            advisories.append(
                (
                    "rustup-default",
                    f"rustup default toolchain `{tc_name}` ({_fmt_src(str(tc_settings))}) is not installed; "
                    "invoking `~/.cargo/bin` tools directly will attempt to download it. Run `rustup default stable` to sync.",
                )
            )

    advisories.extend(_audit_dev_profile(cargo_root, uses_sccache, chain=chain, inc_on=inc_on))

    guide_root = cur_wt_root or cwd
    drifted = _guide_drift_files(guide_root, cwd)
    if drifted:
        advisories.append(
            (
                "guide-drift",
                f"outdated cargoy managed block in {', '.join(drifted)}; run `cargoy setup` to update.",
            )
        )

    if uses_sccache and not inc_on and not inc_off:
        advisories.append(
            (
                "sccache-implicit-incremental",
                "sccache is active with Cargo's implicit incremental dev builds: sccache only caches the "
                "non-incremental units. For worktree/CI workloads prefer `CARGO_INCREMENTAL=0` (the `multi-worktree` profile).",
            )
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

    wt_records: list[dict[str, Any]] = []
    if len(worktrees) > 1:
        total_target = 0
        other_broken: list[str] = []
        _say(f"  worktrees ({len(worktrees)} detected):")
        for wt in worktrees:
            wt_path = Path(wt["path"])
            t_dir = _worktree_target_path(wt_path, cargo_rel)
            info = _inspect_target_path(t_dir)
            branch = wt.get("branch", "detached").replace("refs/heads/", "")
            wt_sz: int | None = None
            if not info["present"]:
                status_text = "no target"
                wt_state = "none"
            elif info["broken"]:
                status_text = f"BROKEN -> {info['resolved']}"
                wt_state = "broken"
                if cur_wt_root is None or wt_path.resolve() != cur_wt_root:
                    other_broken.append(f"{branch} ({info['resolved']})")
            elif info["is_symlink"]:
                wt_state = "symlink"
                status_text = f"symlink -> {info['resolved']}"
                if show_sizes:
                    wt_sz = _cached_size(info["resolved"])
                    total_target += wt_sz
                    status_text = f"{fmt_bytes(wt_sz):>8}  {status_text}"
            else:
                wt_state = "dir"
                if show_sizes:
                    wt_sz = _cached_size(t_dir)
                    total_target += wt_sz
                    status_text = f"{fmt_bytes(wt_sz):>8}  target/"
                else:
                    status_text = "target/"
            _say(f"    - {branch:<24} {status_text}  {wt_path}")
            wt_records.append(
                {
                    "branch": branch,
                    "path": str(wt_path),
                    "target_status": wt_state,
                    "target_path": str(t_dir),
                    "resolved": str(info["resolved"]) if info["resolved"] is not None else None,
                    "size_bytes": wt_sz,
                }
            )
        if other_broken:
            advisories.append(
                (
                    "broken-worktree-symlink",
                    f"{len(other_broken)} worktree(s) have broken target/ symlinks: "
                    + ", ".join(other_broken[:3])
                    + (f" (+{len(other_broken) - 3} more)" if len(other_broken) > 3 else "")
                    + ". External volume may be unmounted.",
                )
            )
        if target_dir:
            conflicts.append(
                f"MULTI-AGENT LOCK RISK: CARGO_TARGET_DIR=`{target_dir}` ({_fmt_src(target_src)}) is shared across "
                f"{len(worktrees)} worktrees. Parallel agents will block on Cargo's file lock. Prefer per-worktree "
                "target/ + shared sccache (or per-worktree targets with `cargoy gc`)."
            )
        if not uses_sccache:
            size_note = f" (total target/ {fmt_bytes(total_target)})" if show_sizes else ""
            advisories.append(
                (
                    "multi-worktree-no-sccache",
                    f"{len(worktrees)} worktrees detected{size_note} without sccache. "
                    "Consider `cargoy init --profile multi-worktree --write` to share compiled deps without lock contention.",
                )
            )

    advisories = [(code, msg) for code, msg in advisories if code.lower() not in ignored_adv]

    if is_json:
        payload: dict[str, Any] = {
            "schema": SCHEMA_DOCTOR,
            "ok": not conflicts,
            "platform": f"{os_key}/{arch}",
            "rustc": rustc_ver,
            "cargo": bool(cargo),
            "workspace": workspace_disp,
            "linker": linker["name"],
            "wrapper": {"value": wrapper, "source": _fmt_src(wrapper_src)},
            "ws_wrapper": {"value": ws_wrapper, "source": _fmt_src(ws_wrapper_src)} if ws_wrapper else None,
            "incremental": {"value": inc_val, "source": _fmt_src(inc_src)},
            "target_dir": {"value": target_dir, "source": _fmt_src(target_src)} if target_dir else None,
            "target": {
                "path": str(cur_target),
                "present": bool(cur_target_info["present"]),
                "is_symlink": bool(cur_target_info["is_symlink"]),
                "is_junction": bool(cur_target_info.get("is_junction", False)),
                "broken": bool(cur_target_info["broken"]),
                "resolved": str(cur_target_info["resolved"]) if cur_target_info["resolved"] is not None else None,
                "size_bytes": cur_target_size,
            },
            "mirror": mirror_json,
            "windows": win_json,
            "sccache": sccache_json,
            "worktrees": wt_records,
            "conflicts": conflicts,
            "advisories": [{"code": code, "message": msg} for code, msg in advisories],
        }
        print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        return 0 if not conflicts else 1

    if conflicts:
        print("\n[conflicts]")
        for i, w in enumerate(conflicts, 1):
            print(f"  {i}. {w}")
    if advisories:
        print("\n[advisories]")
        for i, (code, msg) in enumerate(advisories, 1):
            print(f"  {i}. [{code}] {msg}")
    if not conflicts:
        print("\n[ok] No configuration conflicts detected.")
        return 0
    return 1


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


def generate_config_toml(profile: str, os_key: str, preferred_linker: str | None = None) -> str:
    linker = detect_best_linker(os_key, preferred_linker=preferred_linker)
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
        if linker.get("optional_linker"):
            lines.append(f"# [{linker['target_cfg']}]")
            lines.append(f'# linker = "{linker["optional_linker"]}"')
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
    lines.extend(
        [
            "",
            "# Optional (usually in Cargo.toml): speed up tests and cut target/ size + SSD writes on large workspaces",
            '# [profile.dev.package."*"]',
            "# opt-level = 2",
            "# debug = false",
        ]
    )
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
    preferred_linker = getattr(args, "linker", None)
    content = generate_config_toml(args.profile, os_key, preferred_linker=preferred_linker)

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

- Prefer `cargoy check` over raw `cargo check` after editing `.rs` files: it returns compact root-cause diagnostics (span labels with expected/found, caret + continuation lines, fix suggestions, downstream cascades folded into the root cause) and hides warnings while errors remain. Subdirectory Cargo workspaces (e.g. `src-tauri/Cargo.toml`) are discovered automatically, or pass `--dir PATH`.
- Use `cargoy build`, `cargoy clippy --all-targets`, `cargoy test` (add `--no-run` for compile-only), or `cargoy nextest` for the same treatment. Pass `--timeout SECONDS` on long builds to flush partial diagnostics on timeout or interrupt, and `--include-warnings` only after errors reach 0. `cargoy check --format json` emits `schema: "cargoy.check/1"`.
- Trust the exit code and `ok` field: `FAIL` with `[cargo stderr]` means cargo itself failed (bad manifest, sccache wrapper refusal, build script) even when no compiler diagnostics were parsed.
- Run `cargoy doctor` to audit effective Cargo config (global vs project sccache/incremental conflicts, endpoint reachability, `[profile.dev]` bloat, linker/OS mismatch, shared `CARGO_TARGET_DIR`, outdated setup block — verify with `cargoy setup --check`). Apply its fix hint, e.g. `cargoy init --profile local-fast --write` (single repo) or `cargoy init --profile multi-worktree --write` (parallel git worktrees with sccache).
- Never share one `CARGO_TARGET_DIR` across parallel worktree agents; keep per-worktree `target/` and run `cargoy gc --apply` (add `--merged` or `--merged-only` for clean merged worktrees, `--match PATTERN` to scope by branch/path, `--remove-merged-worktrees` to remove clean merged worktrees themselves, `--sweep-build-hashes` / `--superseded` for Cargo 1.100 per-unit build hashes, `--sweep-incremental` for unused incremental dirs under sccache, `--scan-root` / `--all` across repos) to reclaim space.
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
    found = [cwd / rel for rel in AGENT_GUIDE_FILES if (cwd / rel).is_file()]
    if explicit:
        targets = [Path(f) if Path(f).is_absolute() else cwd / f for f in explicit]
    else:
        targets = found if found else [cwd / "AGENTS.md"]

    check_only = bool(getattr(args, "check", False))
    if check_only:
        if not explicit and not found:
            print("[cargoy setup] missing agent instruction file (none of AGENTS.md, CLAUDE.md, ... found)")
            return 1
        outdated = False
        for target in targets:
            if not target.exists():
                print(f"[cargoy setup] missing {target}")
                outdated = True
                continue
            old = target.read_text(encoding="utf-8", errors="ignore")
            if SETUP_START not in old:
                print(f"[cargoy setup] missing-block {target}")
                outdated = True
            elif _upsert_guide_block(old) != old:
                print(f"[cargoy setup] outdated {target}")
                outdated = True
            else:
                print(f"[cargoy setup] ok {target}")
        return 1 if outdated else 0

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
    raw_bytes = sum(len(ln.encode("utf-8")) for ln in lines)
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
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    return lines[-n:]


def _summarize_test_output(lines: list[str], max_lines: int = 15) -> list[str]:
    """libtest prints its failure blocks and final `test result:` line at the end; keep that tail."""
    clean = [line.rstrip() for line in lines if line.strip()]
    return clean[-max_lines:]


def render_ai_output(
    res: dict[str, Any],
    show_stats: bool = True,
    cargo_rc: int | None = None,
    stderr_tail: list[str] | None = None,
    test_lines: list[str] | None = None,
    subcmd: str | None = None,
    timed_out: bool = False,
    timeout_s: float | None = None,
    interrupted: bool = False,
    elapsed_s: float | None = None,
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
    aborted = timed_out or interrupted
    tests_failed = bool(test_lines) and cargo_rc not in (None, 0) and not aborted
    cargo_failed_without_diag = cargo_rc not in (None, 0) and res["ok"] and not test_lines and not aborted
    ok = res["ok"] and cargo_rc in (None, 0) and not aborted
    status = "OK" if ok else "FAIL"
    meta_parts = [f"{len(res['errors'])} root err"]
    if timed_out:
        meta_parts.append(f"timed out after {timeout_s:g}s" if timeout_s is not None else "timed out")
    elif interrupted:
        meta_parts.append("interrupted")
    elif tests_failed:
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
    if elapsed_s is not None:
        header += f" ({elapsed_s:.1f}s)"
    sections = [header]
    if body:
        sections.append(body)
    if stderr_tail:
        sections.append("[cargo stderr]\n" + "\n".join(stderr_tail))
    if test_lines:
        label = f"[{subcmd or 'test'} output]"
        sections.append(label + "\n" + "\n".join(test_lines))

    raw_stat_bytes = res.get("raw_diagnostic_bytes", 0)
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
    "--format",
    "--color",
)


def _split_test_args(extras: list[str], had_ddash: bool) -> tuple[list[str], list[str]]:
    """Split forwarded args into cargo args and libtest harness args.

    `cargoy test --no-run --nocapture`           -> cargo: [--no-run], harness: [--nocapture]
    `cargoy test -p foo -- --ignored --nocapture` -> cargo: [-p, foo], harness: [--ignored, --nocapture]
    `cargoy test -- --nocapture --exact f`       -> cargo: [],         harness: [--nocapture, --exact, f]
    """
    if "--" in extras:
        idx = extras.index("--")
        return list(extras[:idx]), list(extras[idx + 1 :])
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
    "error: test run failed",
    "error: command ",
)

_CARGO_PROGRESS_PREFIXES = (
    "Compiling ",
    "Checking ",
    "Finished ",
    "Downloading ",
    "Updating ",
    "Blocking ",
    "Fresh ",
    "Locking ",
    "Downloaded ",
    "Adding ",
    "Removing ",
)


_NX_PASS_RE = re.compile(r"^\s*(?:TRY\s+\d+\s+)?PASS\s+\[")
_NX_EVENT_RE = re.compile(
    r"^\s*(?:(?P<try>TRY\s+\d+)\s+)?(?P<kind>FAIL|TIMEOUT|LEAK|SLOW|ABORT)\s+\[[^\]]*\]\s+(?:\(\d+/\d+\)\s+)?(?P<rest>.+)$"
)
_NX_DIVIDER_RE = re.compile(r"^[\u2500\u2501\-=_]{4,}$")
_NX_STREAM_RE = re.compile(r"^(?:---|──)\s*(STDOUT|STDERR):(.+?)(?:---|──)?\s*$")
_NX_PRIORITY_WORDS = ("panicked at", "assertion", "error:", "failed", "left:", "right:", "thread '")


def _pick_nextest_detail_lines(raw_lines: list[str], cap: int) -> list[str]:
    """Pick up to `cap` highest-signal lines from a nextest STDOUT/STDERR failure block."""
    if cap <= 0 or not raw_lines:
        return []
    filtered: list[str] = []
    for raw in raw_lines:
        s = raw.strip()
        if not s or _NX_DIVIDER_RE.match(s):
            continue
        if s.startswith("note: run with `RUST_BACKTRACE=1`"):
            continue
        filtered.append(raw.rstrip())
    if not filtered:
        return []

    chosen_idx: list[int] = []
    chosen_set: set[int] = set()
    for i, line in enumerate(filtered):
        low = line.lower()
        if any(w in low for w in _NX_PRIORITY_WORDS):
            if i not in chosen_set:
                chosen_idx.append(i)
                chosen_set.add(i)
            # Keep the panic message line immediately following `panicked at ...`.
            if "panicked at" in low and i + 1 < len(filtered) and (i + 1) not in chosen_set:
                chosen_idx.append(i + 1)
                chosen_set.add(i + 1)
        if len(chosen_idx) >= cap:
            break

    if len(chosen_idx) < cap:
        for i in range(len(filtered)):
            if i not in chosen_set:
                chosen_idx.append(i)
                chosen_set.add(i)
                if len(chosen_idx) >= cap:
                    break

    chosen_idx.sort()
    return [_truncate(filtered[i], 200) for i in chosen_idx[:cap]]


def _summarize_nextest_output(stderr_text: str, max_lines: int = 30) -> list[str]:
    """Keep all nextest failure/slow/timeout headlines, key detail snippets, and summary lines."""
    cleaned: list[str] = []
    events: list[str] = []
    seen_event_keys: set[tuple[str, str]] = set()
    blocks: list[tuple[str, list[str]]] = []
    summary_lines: list[str] = []
    cur_block: tuple[str, list[str]] | None = None

    for raw in stderr_text.splitlines():
        s = raw.strip()
        if not s:
            continue
        if s.startswith(_CARGO_PROGRESS_PREFIXES):
            continue
        if _NX_PASS_RE.match(s):
            cur_block = None
            continue
        cleaned.append(raw.rstrip())
        if _NX_DIVIDER_RE.match(s):
            cur_block = None
            continue

        m_evt = _NX_EVENT_RE.match(s)
        if m_evt:
            cur_block = None
            try_pfx = (m_evt.group("try") or "").strip()
            kind = f"{try_pfx} {m_evt.group('kind')}".strip()
            key = (kind, m_evt.group("rest").strip())
            if key not in seen_event_keys:
                seen_event_keys.add(key)
                events.append(raw.rstrip())
            continue

        if s.startswith(("Summary [", "Canceling due to")) or s == "error: test run failed":
            cur_block = None
            summary_lines.append(raw.rstrip())
            continue

        m_stream = _NX_STREAM_RE.match(s)
        if m_stream:
            buf: list[str] = []
            cur_block = (raw.rstrip(), buf)
            blocks.append(cur_block)
            continue

        if cur_block is not None:
            cur_block[1].append(raw.rstrip())

    if not events and not summary_lines:
        return cleaned[-max_lines:]

    kept_summary = summary_lines[-4:]
    rem_budget = max(1, max_lines - len(kept_summary))

    if len(events) > rem_budget:
        if rem_budget >= 2:
            omitted = len(events) - (rem_budget - 1)
            out = events[: rem_budget - 1] + [f"... (+{omitted} more test events omitted)"]
        else:
            out = events[:rem_budget]
        return out + kept_summary

    out = list(events)
    detail_budget = rem_budget - len(events)
    nonempty_blocks = [(hdr, buf) for hdr, buf in blocks if _pick_nextest_detail_lines(buf, 1)]
    if detail_budget > 0 and nonempty_blocks:
        per_block = min(5, max(1, detail_budget // len(nonempty_blocks)))
        if detail_budget < len(nonempty_blocks):
            per_block = 1
        used_detail = 0
        for hdr, buf in nonempty_blocks:
            left = detail_budget - used_detail
            if left <= 0:
                break
            take = min(per_block, left)
            if take >= 2:
                snippets = _pick_nextest_detail_lines(buf, take - 1)
                if snippets:
                    out.append(hdr)
                    out.extend(snippets)
                    used_detail += 1 + len(snippets)
            else:
                snippets = _pick_nextest_detail_lines(buf, 1)
                if snippets:
                    out.extend(snippets)
                    used_detail += len(snippets)

    return out + kept_summary


def _stop_process(proc: subprocess.Popen[str], *, force: bool = False) -> None:
    """Terminate the spawned cargo/shim process AND all descendant rustc/linker processes."""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=3.0,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        if proc.poll() is None:
            try:
                proc.kill() if force else proc.terminate()
            except OSError:
                pass
        return

    sig = signal.SIGKILL if force else signal.SIGTERM
    if hasattr(os, "killpg"):
        try:
            os.killpg(proc.pid, sig)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill() if force else proc.terminate()
    except OSError:
        return


def _run_cargo_streaming(
    cmd: list[str],
    timeout: float | None = None,
    cwd: Path | None = None,
    *,
    heartbeat: float | None = 30.0,
    stream_progress: bool = True,
) -> dict[str, Any]:
    """Run Cargo with line-by-line stdout capture so partial diagnostics survive timeout/interrupt."""
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd) if cwd else None,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True
    start_t = time.monotonic()
    proc = subprocess.Popen(cmd, **popen_kwargs)
    stdout_lines: list[str] = []
    stderr_chunks: list[str] = []
    timed_out = False
    interrupted = False
    interrupt_sig: int | None = None
    stop_lock = threading.Lock()
    prog_lock = threading.Lock()
    stop_hb = threading.Event()
    last_emit = start_t
    last_progress_line = ""
    lock_warned = False

    def _drain_stderr() -> None:
        nonlocal last_emit, last_progress_line, lock_warned
        if proc.stderr is None:
            return
        try:
            for err_line in proc.stderr:
                stderr_chunks.append(err_line)
                stripped = err_line.strip()
                if not stripped:
                    continue
                is_progress = stripped.startswith(_CARGO_PROGRESS_PREFIXES) or stripped.startswith("Running ")
                emit_lock_line: str | None = None
                with prog_lock:
                    if is_progress:
                        last_progress_line = _truncate(stripped, 100)
                    if stream_progress and "Blocking waiting for file lock" in stripped and not lock_warned:
                        lock_warned = True
                        last_emit = time.monotonic()
                        emit_lock_line = f"[cargoy] {stripped}\n"
                if emit_lock_line is not None:
                    try:
                        sys.stderr.write(emit_lock_line)
                        sys.stderr.flush()
                    except OSError:
                        pass
        except (OSError, ValueError):
            pass

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    hb_thread: threading.Thread | None = None
    if stream_progress and heartbeat is not None and heartbeat > 0:
        def _heartbeat_loop() -> None:
            nonlocal last_emit
            wait_step = min(1.0, max(0.05, heartbeat))
            while not stop_hb.wait(timeout=wait_step):
                if proc.poll() is not None:
                    break
                now_t = time.monotonic()
                msg: str | None = None
                with prog_lock:
                    if now_t - last_emit >= heartbeat:
                        last_emit = now_t
                        elapsed = int(now_t - start_t)
                        suffix = f": {last_progress_line}" if last_progress_line else ""
                        msg = f"[cargoy] still running ({elapsed}s){suffix}\n"
                if msg is not None:
                    try:
                        sys.stderr.write(msg)
                        sys.stderr.flush()
                    except OSError:
                        pass

        hb_thread = threading.Thread(target=_heartbeat_loop, daemon=True)
        hb_thread.start()

    timer: threading.Timer | None = None

    def _on_timeout() -> None:
        nonlocal timed_out
        with stop_lock:
            if proc.poll() is None:
                timed_out = True
                _stop_process(proc)

    if timeout is not None and timeout > 0:
        timer = threading.Timer(timeout, _on_timeout)
        timer.daemon = True
        timer.start()

    prev_sigterm = None
    sigterm_installed = False
    if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
        def _on_sigterm(_signum: int, _frame: Any) -> None:
            nonlocal interrupted, interrupt_sig
            with stop_lock:
                interrupted = True
                interrupt_sig = signal.SIGTERM
                _stop_process(proc)

        prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
        sigterm_installed = True

    try:
        if proc.stdout is not None:
            for line in proc.stdout:
                stdout_lines.append(line)
    except KeyboardInterrupt:
        with stop_lock:
            interrupted = True
            interrupt_sig = getattr(signal, "SIGINT", None)
            _stop_process(proc)
    finally:
        stop_hb.set()
        if hb_thread is not None:
            hb_thread.join(timeout=1.0)
        if timer is not None:
            timer.cancel()
        if sigterm_installed:
            signal.signal(signal.SIGTERM, prev_sigterm)
        if proc.poll() is None:
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                _stop_process(proc, force=True)
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
        if proc.stdout is not None:
            proc.stdout.close()
        stderr_thread.join(timeout=2.0)
        if proc.stderr is not None:
            proc.stderr.close()

    if timed_out:
        rc = 124
    elif interrupted:
        rc = 143 if interrupt_sig == getattr(signal, "SIGTERM", object()) else 130
    else:
        rc = proc.returncode if proc.returncode is not None else 1

    return {
        "rc": rc,
        "stdout_lines": stdout_lines,
        "stderr_text": "".join(stderr_chunks),
        "timed_out": timed_out,
        "interrupted": interrupted,
        "elapsed_s": round(time.monotonic() - start_t, 2),
    }


def _stderr_root_errors(text: str) -> list[str]:
    """Extract actionable cargo stderr errors (e.g. build-script failures) when compiler diagnostics exist."""
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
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


def _has_manifest_path_arg(cargo_args: list[str]) -> bool:
    return any(a == "--manifest-path" or a.startswith("--manifest-path=") for a in cargo_args)


def cmd_cargo_wrap(subcmd: str, args: argparse.Namespace) -> int:
    cargo_rc: int | None = None
    stderr_text = ""
    test_lines: list[str] = []
    timed_out = False
    interrupted = False
    elapsed_s: float | None = None
    timeout_s = getattr(args, "timeout", None)

    if args.stdin:
        lines = sys.stdin.read().splitlines()
    else:
        if not shutil.which("cargo"):
            print("[cargoy] ERROR: `cargo` not found in PATH.", file=sys.stderr)
            return 127
        cwd = Path(getattr(args, "dir", ".")).resolve()
        if _has_manifest_path_arg(args.cargo_args):
            run_cwd = cwd
        else:
            worktrees = get_git_worktrees(cwd)
            cur_wt_root = _find_current_worktree_root(cwd, worktrees)
            run_cwd = _discover_cargo_root(cwd, cur_wt_root)

        if subcmd == "nextest":
            if not shutil.which("cargo-nextest"):
                print(
                    "[cargoy] ERROR: `cargo-nextest` not found in PATH. "
                    "Install it (e.g. `cargo binstall cargo-nextest`) or use `cargoy test`.",
                    file=sys.stderr,
                )
                return 127
            cargo_cmd = ["cargo", "nextest", "run", "--cargo-message-format=json"]
            has_status_level = (
                any(a == "--status-level" or a.startswith("--status-level=") for a in args.cargo_args)
                or "NEXTEST_STATUS_LEVEL" in os.environ
            )
            if not has_status_level:
                cargo_cmd.append("--status-level=fail")
            if args.had_ddash and "--" not in args.cargo_args:
                cargo_cmd.extend(["--", *args.cargo_args])
            else:
                cargo_cmd.extend(args.cargo_args)
        else:
            cargo_cmd = ["cargo", subcmd, "--message-format=json"]
            if subcmd == "test":
                cargo_args, harness_args = _split_test_args(args.cargo_args, args.had_ddash)
                cargo_cmd.extend(cargo_args)
                if harness_args:
                    cargo_cmd.extend(["--", *harness_args])
            else:
                cargo_cmd.extend(args.cargo_args)

        quiet = bool(getattr(args, "quiet", False))
        raw_hb = getattr(args, "heartbeat", 30.0)
        hb = 0.0 if quiet else (30.0 if raw_hb is None else float(raw_hb))
        if hb == 30.0 and not quiet:
            run_res = _run_cargo_streaming(cargo_cmd, timeout=timeout_s, cwd=run_cwd)
        else:
            run_res = _run_cargo_streaming(
                cargo_cmd,
                timeout=timeout_s,
                cwd=run_cwd,
                heartbeat=hb,
                stream_progress=not quiet,
            )
        cargo_rc = run_res["rc"]
        stderr_text = run_res["stderr_text"]
        timed_out = bool(run_res["timed_out"])
        interrupted = bool(run_res["interrupted"])
        raw_elapsed = run_res.get("elapsed_s")
        elapsed_s = float(raw_elapsed) if raw_elapsed is not None else None
        lines = [line.rstrip("\r\n") for line in run_res["stdout_lines"]]
        if subcmd == "test":
            non_json = [line for line in lines if line.strip() and not line.lstrip().startswith("{")]
            if non_json:
                test_lines = _summarize_test_output(non_json)

    res = compress_cargo_json_stream(
        lines,
        max_errors=args.max_errors,
        include_warnings=args.include_warnings,
        fold_cascades=not getattr(args, "no_cascade_fold", False),
    )

    if subcmd == "nextest" and not args.stdin and not res["errors"]:
        nx_lines = _summarize_nextest_output(stderr_text)
        if cargo_rc == 0 and not timed_out and not interrupted:
            summary_only = [line for line in nx_lines if "Summary [" in line]
            test_lines = summary_only[-2:] if summary_only else []
        else:
            test_lines = nx_lines

    cargo_failed = cargo_rc not in (None, 0)
    stderr_tail: list[str] = []
    if cargo_failed and not test_lines:
        if res["errors"]:
            # Compiler diagnostics were parsed; only surface cargo-level errors that would
            # otherwise be hidden (e.g. a failing build script).
            stderr_tail = _stderr_root_errors(stderr_text)
        else:
            stderr_tail = _tail_lines(stderr_text, 15)
    if (timed_out or interrupted) and not res["errors"] and not stderr_tail and not test_lines:
        stderr_tail = _tail_lines(stderr_text, 15)

    ok = res["ok"] and cargo_rc in (None, 0) and not timed_out and not interrupted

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
        if timed_out:
            payload["timed_out"] = True
        if interrupted:
            payload["interrupted"] = True
        if elapsed_s is not None:
            payload["elapsed_s"] = elapsed_s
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
                timed_out=timed_out,
                timeout_s=timeout_s,
                interrupted=interrupted,
                elapsed_s=elapsed_s,
            )
        )

    if args.stdin:
        return 0 if res["ok"] else 1
    return 0 if ok else (cargo_rc or 1)


# ---------------------------------------------------------------------------
# gc
# ---------------------------------------------------------------------------


_HEX16_RE = re.compile(r"^[0-9a-f]{16}$")


def _git_main_ref(worktrees: list[dict[str, str]]) -> str:
    if not worktrees:
        return "HEAD"
    wt0 = worktrees[0]
    return wt0.get("branch") or wt0.get("head") or "HEAD"


def _is_worktree_merged(cwd: Path, wt: dict[str, str], main_ref: str) -> bool:
    wt_ref = wt.get("branch") or wt.get("head") or ""
    if not wt_ref or wt_ref == main_ref:
        return False
    rc, _, _ = run_cmd_capture(["git", "merge-base", "--is-ancestor", wt_ref, main_ref], cwd=cwd)
    return rc == 0


def _is_worktree_dirty(wt_path: Path) -> bool | None:
    if not wt_path.is_dir():
        return None
    rc, out, _ = run_cmd_capture(["git", "status", "--porcelain"], cwd=wt_path)
    if rc != 0:
        return None
    return bool(out.strip())


def _is_file_locked(lock_file: Path) -> bool:
    """Probe non-blockingly whether another process holds an exclusive lock on `lock_file`."""
    if fcntl is not None:
        fd: int | None = None
        locked = False
        try:
            fd = os.open(str(lock_file), os.O_RDONLY)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
            return False
        except BlockingIOError:
            return True
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                return True
            return False
        finally:
            if fd is not None:
                if locked:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    os.close(fd)
                except OSError:
                    pass

    if sys.platform == "win32" and msvcrt is not None:
        fd = None
        locked = False
        try:
            fd = os.open(str(lock_file), os.O_RDONLY)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            locked = True
            return False
        except PermissionError as exc:
            if getattr(exc, "winerror", None) in (32, 33) or exc.errno in (errno.EACCES, errno.EAGAIN):
                return True
            return False
        except OSError as exc:
            if getattr(exc, "winerror", None) in (32, 33) or exc.errno in (
                errno.EACCES,
                errno.EAGAIN,
                errno.EDEADLK,
            ):
                return True
            return False
        finally:
            if fd is not None:
                if locked:
                    try:
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                try:
                    os.close(fd)
                except OSError:
                    pass
    return False


def _is_target_locked(target_dir: Path) -> bool:
    """Return True if an existing Cargo lock file inside `target_dir` is actively held."""
    if not target_dir.is_dir() or _is_link_or_junction(target_dir):
        return False
    candidates: list[Path] = []
    top_lock = target_dir / ".cargo-lock"
    if top_lock.is_file() and not top_lock.is_symlink():
        candidates.append(top_lock)
    try:
        with os.scandir(target_dir) as it:
            for entry in it:
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                prof_path = Path(entry.path)
                if _is_junction(prof_path):
                    continue
                lf = prof_path / ".cargo-lock"
                if lf.is_file() and not lf.is_symlink():
                    candidates.append(lf)
    except OSError:
        pass

    for lf in candidates:
        if _is_file_locked(lf):
            return True
    return False


def _worktree_matches_patterns(branch: str, wt_path: Path, t_dir: Path, patterns: list[str]) -> bool:
    if not patterns:
        return True
    haystacks = (branch, str(wt_path), str(t_dir))
    for pat in patterns:
        if any(ch in pat for ch in ("*", "?", "[")):
            if any(fnmatch.fnmatchcase(h, pat) for h in haystacks):
                return True
        elif any(pat in h for h in haystacks):
            return True
    return False


def _detect_hash_unit_key(crate_name: str, h_path: Path) -> str:
    """Derive a per-compilation-unit grouping key from `<hash>/out/` artifact filenames."""
    out_dir = h_path / "out"
    if not out_dir.is_dir() or _is_link_or_junction(out_dir):
        return crate_name
    h_hex = h_path.name
    pat = re.compile(r"^(.+)-" + re.escape(h_hex) + r"(?:(\.[^.]+.*)|$)")
    stems_bin: list[str] = []
    stems_rlib: list[str] = []
    stems_rmeta: list[str] = []
    stems_d: list[str] = []
    try:
        with os.scandir(out_dir) as it:
            for entry in it:
                m = pat.match(entry.name)
                if not m:
                    continue
                raw_stem = m.group(1)
                suffix = m.group(2) or ""
                if suffix == "" or suffix == ".exe" or suffix.endswith(".rcgu.o"):
                    stems_bin.append(raw_stem)
                elif suffix in (".rlib", ".so", ".dylib", ".a") and raw_stem.startswith("lib"):
                    stems_rlib.append(raw_stem[3:])
                elif suffix in (".dll", ".lib"):
                    stems_rlib.append(raw_stem)
                elif suffix == ".rmeta":
                    stem = raw_stem[3:] if raw_stem.startswith("lib") else raw_stem
                    stems_rmeta.append(stem)
                elif suffix == ".d":
                    stems_d.append(raw_stem)
    except OSError:
        return crate_name

    if stems_bin:
        return f"bin:{min(stems_bin)}"
    if stems_rlib:
        return f"rlib:{min(stems_rlib)}"
    if stems_rmeta:
        return f"rmeta:{min(stems_rmeta)}"
    if stems_d:
        return f"unit:{min(stems_d)}"
    return crate_name


def _scan_stale_build_hashes(
    target_dir: Path, stale_before: float, *, include_superseded: bool = False
) -> list[tuple[str, str, Path, int, float]]:
    """Scan Cargo 1.100 per-crate build hash dirs (`target/<profile>/build/<crate>/<16hex>`).

    Groups hashes per compilation unit within each crate so sibling test/bin targets in the
    same crate do not evict one another. When `include_superseded=True`, prunes older hashes
    for any unit with >1 version regardless of `stale_before`, always keeping the newest
    hash per unit. Ignores legacy `<crate>-<16hex>` directories as well as symlinks.
    Returns list of (profile_name, crate_name, hash_dir, size_bytes, age_days).
    """
    if not target_dir.is_dir() or _is_link_or_junction(target_dir):
        return []
    now = time.time()
    results: list[tuple[str, str, Path, int, float]] = []
    try:
        prof_entries = list(os.scandir(target_dir))
    except OSError:
        return []

    for prof_entry in prof_entries:
        if prof_entry.name.startswith("."):
            continue
        try:
            if prof_entry.is_symlink() or not prof_entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        prof_path = Path(prof_entry.path)
        if _is_junction(prof_path):
            continue
        build_dir = prof_path / "build"
        if not build_dir.is_dir() or _is_link_or_junction(build_dir):
            continue
        try:
            crate_entries = list(os.scandir(build_dir))
        except OSError:
            continue
        for crate_entry in crate_entries:
            try:
                if crate_entry.is_symlink() or not crate_entry.is_dir(follow_symlinks=False):
                    continue
                if _is_junction(Path(crate_entry.path)):
                    continue
                sub_entries = list(os.scandir(crate_entry.path))
            except OSError:
                continue

            hash_dirs: list[Path] = []
            for h_entry in sub_entries:
                if not _HEX16_RE.match(h_entry.name):
                    continue
                try:
                    if h_entry.is_symlink() or not h_entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                h_path = Path(h_entry.path)
                if _is_junction(h_path):
                    continue
                fp_dir = h_path / "fingerprint"
                out_dir = h_path / "out"
                has_fp = fp_dir.is_dir() and not _is_link_or_junction(fp_dir)
                has_out = out_dir.is_dir() and not _is_link_or_junction(out_dir)
                if has_fp or has_out:
                    hash_dirs.append(h_path)

            if len(hash_dirs) <= 1:
                continue

            unit_groups: dict[str, list[Path]] = {}
            for h_path in hash_dirs:
                unit_key = _detect_hash_unit_key(crate_entry.name, h_path)
                unit_groups.setdefault(unit_key, []).append(h_path)

            for group in unit_groups.values():
                if len(group) <= 1:
                    continue
                if include_superseded:
                    measured: list[tuple[Path, int, float]] = []
                    for h_path in group:
                        sz, latest = dir_stats(h_path)
                        measured.append((h_path, sz, latest))
                    newest = max(measured, key=lambda item: (item[2], item[0].name))
                    for h_path, sz, latest in measured:
                        if h_path == newest[0]:
                            continue
                        age_days = (now - latest) / 86400.0 if latest else float("inf")
                        results.append((prof_entry.name, crate_entry.name, h_path, sz, age_days))
                    continue

                scanned: list[tuple[bool, Path, int, float]] = []
                any_active = False
                for h_path in group:
                    is_stale, sz, latest = dir_stale_scan(h_path, stale_before)
                    if not is_stale:
                        any_active = True
                    scanned.append((is_stale, h_path, sz, latest))

                stale_items = [item for item in scanned if item[0]]
                if not stale_items:
                    continue
                if not any_active and len(stale_items) == len(group):
                    newest = max(stale_items, key=lambda item: (item[3], item[1].name))
                    stale_items = [item for item in stale_items if item[1] != newest[1]]

                for _, h_path, sz, latest in stale_items:
                    age_days = (now - latest) / 86400.0 if latest else float("inf")
                    results.append((prof_entry.name, crate_entry.name, h_path, sz, age_days))

    results.sort(key=lambda r: (-r[3], r[0], r[1], str(r[2])))
    return results


def _scan_stale_incremental_dirs(target_dir: Path) -> list[tuple[str, Path, int]]:
    """Find non-empty `target/<profile>/incremental/` directories (unused when sccache is active)."""
    if not target_dir.is_dir() or _is_link_or_junction(target_dir):
        return []
    results: list[tuple[str, Path, int]] = []
    try:
        prof_entries = list(os.scandir(target_dir))
    except OSError:
        return []
    for prof_entry in prof_entries:
        if prof_entry.name.startswith("."):
            continue
        try:
            if prof_entry.is_symlink() or not prof_entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        prof_path = Path(prof_entry.path)
        if _is_junction(prof_path):
            continue
        inc_dir = prof_path / "incremental"
        if not inc_dir.is_dir() or _is_link_or_junction(inc_dir):
            continue
        try:
            with os.scandir(inc_dir) as it:
                has_entries = any(True for _ in it)
        except OSError:
            continue
        if not has_entries:
            continue
        sz = dir_stats(inc_dir)[0]
        results.append((prof_entry.name, inc_dir, sz))
    results.sort(key=lambda r: (-r[2], r[0]))
    return results


def _nearest_existing_dir(path: Path) -> Path | None:
    cur = path
    while True:
        try:
            if cur.exists() and not _is_link_or_junction(cur):
                return cur
        except OSError:
            pass
        if cur.parent == cur:
            return None
        cur = cur.parent


def _measure_volumes_free(paths: list[Path]) -> dict[int, tuple[Path, int]]:
    """Snapshot free bytes per unique filesystem device (`st_dev`) covering `paths`."""
    volumes: dict[int, tuple[Path, int]] = {}
    for p in paths:
        anchor = _nearest_existing_dir(p)
        if anchor is None:
            continue
        try:
            dev = anchor.stat().st_dev
            if dev not in volumes:
                volumes[dev] = (anchor, shutil.disk_usage(anchor).free)
        except OSError:
            continue
    return volumes


def _calc_actual_disk_freed(before: dict[int, tuple[Path, int]]) -> int | None:
    """Compute actual physical disk space freed across previously snapshotted filesystems."""
    if not before:
        return None
    total_freed = 0
    measured = False
    for _, (anchor, free_before) in before.items():
        target = anchor if anchor.exists() else _nearest_existing_dir(anchor)
        if target is None:
            continue
        try:
            free_after = shutil.disk_usage(target).free
            measured = True
            if free_after > free_before:
                total_freed += free_after - free_before
        except OSError:
            continue
    return total_freed if measured else None


def _discover_repos_under_roots(scan_roots: list[Path], max_depth: int = 3) -> list[Path]:
    """Discover distinct Rust repository roots under `scan_roots` (BFS up to `max_depth`)."""
    repos: list[Path] = []
    seen_main_roots: set[Path] = set()
    queue: list[tuple[Path, int]] = []
    for root in scan_roots:
        if root.is_dir() and not _is_link_or_junction(root):
            queue.append((root.resolve(), 0))

    while queue:
        cur, depth = queue.pop(0)
        has_manifest = (cur / "Cargo.toml").is_file()
        git_entry = cur / ".git"
        has_git_dir = git_entry.is_dir() and not _is_link_or_junction(git_entry)
        has_git_file = git_entry.is_file()
        if has_git_file:
            wts = get_git_worktrees(cur)
            if wts and wts[0].get("path"):
                main_p = Path(wts[0]["path"]).resolve()
                if ((main_p / "Cargo.toml").is_file() or (_discover_cargo_root(main_p, main_p) / "Cargo.toml").is_file()) and main_p not in seen_main_roots:
                    seen_main_roots.add(main_p)
                    repos.append(main_p)
            continue

        is_rust_repo = has_manifest or (
            has_git_dir and (_discover_cargo_root(cur, cur) / "Cargo.toml").is_file()
        )
        if is_rust_repo:
            repo_path = cur.resolve()
            if has_git_dir or has_manifest:
                wts = get_git_worktrees(cur)
                if wts and wts[0].get("path"):
                    main_p = Path(wts[0]["path"]).resolve()
                    if (main_p / "Cargo.toml").is_file() or (_discover_cargo_root(main_p, main_p) / "Cargo.toml").is_file():
                        repo_path = main_p
            if repo_path not in seen_main_roots:
                seen_main_roots.add(repo_path)
                repos.append(repo_path)
            continue

        if depth >= max_depth:
            continue
        try:
            children = sorted(os.scandir(cur), key=lambda e: e.name)
        except OSError:
            continue
        for entry in children:
            if entry.name.startswith(".") or entry.name in _SKIP_SCAN_DIRS:
                continue
            try:
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            child = Path(entry.path)
            if _is_junction(child):
                continue
            queue.append((child, depth + 1))

    return repos


def _can_remove_worktree(wt_path: Path, cwd: Path, cur_wt_root: Path | None) -> bool:
    if not wt_path.is_dir():
        return False
    resolved_wt = wt_path.resolve()
    if cur_wt_root is not None and resolved_wt == cur_wt_root.resolve():
        return False
    resolved_cwd = cwd.resolve()
    if resolved_cwd == resolved_wt or resolved_cwd.is_relative_to(resolved_wt):
        return False
    return True


def _prune_hint(prunable_count: int) -> None:
    if prunable_count > 0:
        print(
            f"[cargoy gc] {prunable_count} prunable worktree(s) detected; "
            "run `git worktree prune` (or `cargoy gc --apply --prune`) to drop stale metadata."
        )


def _run_gc_single(
    repo_dir: Path,
    args: argparse.Namespace,
    user_cfg: dict[str, Any],
    *,
    emit: bool = True,
    measure_disk: bool = True,
) -> dict[str, Any]:
    cwd = repo_dir.resolve()
    worktrees = get_git_worktrees(cwd)
    cur_wt_root = _find_current_worktree_root(cwd, worktrees)
    cargo_root = _discover_cargo_root(cwd, cur_wt_root)
    cargo_rel = (
        cargo_root.relative_to(cur_wt_root)
        if cur_wt_root is not None and cargo_root.is_relative_to(cur_wt_root)
        else Path(".")
    )
    allowed_roots = _merge_allowed_symlink_roots(getattr(args, "follow_symlinks_under", None), user_cfg)
    remove_merged_wt = bool(getattr(args, "remove_merged_worktrees", False))
    merged_only = bool(getattr(args, "merged_only", False))
    include_merged = bool(getattr(args, "merged", False)) or merged_only or remove_merged_wt
    match_patterns = list(getattr(args, "match_patterns", None) or [])
    show_sizes = bool(getattr(args, "sizes", False))
    sweep_superseded = bool(getattr(args, "superseded", False))
    sweep_hashes = bool(getattr(args, "sweep_build_hashes", False)) or sweep_superseded
    sweep_inc = bool(getattr(args, "sweep_incremental", False))
    raw_stale = getattr(args, "stale_days", None)
    stale_days = (
        float(raw_stale)
        if raw_stale is not None
        else (float(user_cfg["stale_days"]) if user_cfg.get("stale_days") is not None else 3.0)
    )

    def _say(line: str) -> None:
        if emit:
            print(line)

    now = time.time()
    stale_sec = stale_days * 86400
    stale_before = now - stale_sec

    # Candidate tuple: (display_path, delete_dir_path, is_symlink, branch, size_bytes, age_days)
    raw_candidates: list[tuple[Path, Path, bool, str, int, float]] = []
    rm_wt_candidates: list[tuple[Path, str]] = []
    prunable: list[dict[str, str]] = []
    has_secondary_targets = False
    wt_records: list[dict[str, Any]] = []
    retained_targets: list[tuple[str, Path]] = []
    retained_seen: set[Path] = set()

    def _add_retained(label: str, path: Path) -> None:
        rp = path.resolve()
        if rp not in retained_seen:
            retained_seen.add(rp)
            retained_targets.append((label, rp))

    if not worktrees:
        t_dir = cargo_root / "target"
        info = _inspect_target_path(t_dir)
        matched_single = not match_patterns or _worktree_matches_patterns("main", cwd, t_dir, match_patterns)
        if info["broken"]:
            _say(f"[cargoy gc] Not a multi-worktree repo. Broken target/ symlink: {t_dir} -> {info['resolved']}")
        elif info["is_symlink"]:
            _say(f"[cargoy gc] Not a multi-worktree repo. Symlinked target/: {t_dir} -> {info['resolved']}")
            if (
                matched_single
                and allowed_roots
                and info["resolved"] is not None
                and info["resolved"].is_dir()
                and _is_under_allowed_roots(info["resolved"], allowed_roots)
            ):
                _add_retained("main", info["resolved"])
        elif info["present"]:
            sz = dir_size_bytes(t_dir)
            _say(f"[cargoy gc] Not a multi-worktree repo. Local target/: {fmt_bytes(sz)}")
            if matched_single:
                _add_retained("main", t_dir)
        else:
            _say("[cargoy gc] No git worktrees or target/ directory found.")
        candidates: list[tuple[Path, Path, bool, str, int, float]] = []
    else:
        prunable = [wt for wt in worktrees if wt.get("prunable") == "true"]
        main_ref = _git_main_ref(worktrees)
        protected_resolved: set[Path] = set()
        entries: list[tuple[int, dict[str, str], Path, str, bool, bool, dict[str, Any]]] = []
        allowed_entries: list[tuple[str, Path]] = []

        mode_bits = [f"stale threshold: {stale_days}d"]
        if merged_only:
            mode_bits.append("merged-only=on")
        elif include_merged:
            mode_bits.append("merged=on")
        if sweep_superseded:
            mode_bits.append("superseded=on")
        if match_patterns:
            mode_bits.append(f"match={','.join(match_patterns)}")
        _say(f"[cargoy gc] Scanning {len(worktrees)} worktrees ({', '.join(mode_bits)})...")
        for idx, wt in enumerate(worktrees):
            wt_path = Path(wt["path"])
            t_dir = _worktree_target_path(wt_path, cargo_rel)
            info = _inspect_target_path(t_dir)
            branch = wt.get("branch", "detached").replace("refs/heads/", "")
            is_main = idx == 0
            is_prunable = wt.get("prunable") == "true"
            if not info["present"]:
                if remove_merged_wt and not is_main and not is_prunable:
                    if match_patterns and not _worktree_matches_patterns(branch, wt_path, t_dir, match_patterns):
                        continue
                    if _is_worktree_merged(cwd, wt, main_ref):
                        dirty = _is_worktree_dirty(wt_path)
                        if dirty is True:
                            _say(f"  [DIRTY ] {branch:<22} {'skip':>8}  {wt_path} (merged, uncommitted changes — skipped)")
                            wt_records.append(
                                {
                                    "branch": branch,
                                    "path": str(wt_path),
                                    "target_path": str(t_dir),
                                    "resolved": None,
                                    "status": "dirty",
                                    "size_bytes": None,
                                    "age_days": None,
                                    "selected": False,
                                    "remove_worktree": False,
                                }
                            )
                        elif dirty is False:
                            if _can_remove_worktree(wt_path, cwd, cur_wt_root):
                                _say(f"  [RM-WT ] {branch:<22} {'remove':>8}  {wt_path} (merged, clean — worktree will be removed)")
                                rm_wt_candidates.append((wt_path, branch))
                                wt_records.append(
                                    {
                                        "branch": branch,
                                        "path": str(wt_path),
                                        "target_path": str(t_dir),
                                        "resolved": None,
                                        "status": "merged",
                                        "size_bytes": 0,
                                        "age_days": None,
                                        "selected": False,
                                        "remove_worktree": True,
                                    }
                                )
                            else:
                                _say(f"  [KEPT  ] {branch:<22} {'skip':>8}  {wt_path} (contains current working directory)")
                continue
            if not is_main:
                has_secondary_targets = True
            if info["broken"]:
                _say(
                    f"  [BROKEN] {branch:<22} {'skip':>8}  {t_dir} -> {info['resolved']} "
                    "(dangling target symlink; never pruned)"
                )
                wt_records.append(
                    {
                        "branch": branch,
                        "path": str(wt_path),
                        "target_path": str(t_dir),
                        "resolved": str(info["resolved"]) if info["resolved"] is not None else None,
                        "status": "broken",
                        "size_bytes": None,
                        "age_days": None,
                        "selected": False,
                    }
                )
                continue
            if is_main and info["resolved"] is not None:
                protected_resolved.add(info["resolved"])
            entries.append((idx, wt, t_dir, branch, is_main, is_prunable, info))

        queued_resolved: set[Path] = set()
        for _idx, wt, t_dir, branch, is_main, is_prunable, info in entries:
            resolved = info["resolved"]
            wt_path = Path(wt["path"])
            is_sym = bool(info["is_symlink"])
            if is_sym:
                allowed = (
                    bool(allowed_roots)
                    and resolved is not None
                    and resolved.is_dir()
                    and not _is_link_or_junction(resolved)
                    and _is_under_allowed_roots(resolved, allowed_roots)
                )
                if not allowed:
                    _say(
                        f"  [SYMLINK] {branch:<22} {'skip':>8}  {t_dir} -> {resolved} "
                        "(symlinked target dir; pass --follow-symlinks-under <root> or configure ~/.config/cargoy/config.toml)"
                    )
                    wt_records.append(
                        {
                            "branch": branch,
                            "path": str(wt_path),
                            "target_path": str(t_dir),
                            "resolved": str(resolved) if resolved is not None else None,
                            "status": "symlink",
                            "size_bytes": None,
                            "age_days": None,
                            "selected": False,
                        }
                    )
                    continue
            scan_path = resolved if is_sym else t_dir
            loc_str = f"{t_dir} -> {resolved}" if is_sym else f"{t_dir}"
            matches_filter = not match_patterns or _worktree_matches_patterns(branch, wt_path, t_dir, match_patterns)
            if scan_path is not None and matches_filter:
                allowed_entries.append((branch, scan_path))

            if is_main:
                if show_sizes:
                    sz, latest = dir_stats(scan_path)
                    age_days = (now - latest) / 86400.0 if latest else float("inf")
                    _say(f"  [MAIN  ] {branch:<22} {fmt_bytes(sz):>8}  age={age_days:.1f}d  {loc_str}")
                    wt_sz: int | None = sz
                    wt_age: float | None = round(age_days, 2) if age_days != float("inf") else None
                else:
                    _say(f"  [MAIN  ] {branch:<22} {'kept':>8}  {loc_str}")
                    wt_sz = None
                    wt_age = None
                wt_records.append(
                    {
                        "branch": branch,
                        "path": str(wt_path),
                        "target_path": str(t_dir),
                        "resolved": str(resolved) if resolved is not None else None,
                        "status": "main",
                        "size_bytes": wt_sz,
                        "age_days": wt_age,
                        "selected": False,
                    }
                )
                continue

            if not matches_filter:
                _say(f"  [SKIP  ] {branch:<22} {'filter':>8}  {loc_str} (did not match --match)")
                if resolved is not None:
                    protected_resolved.add(resolved)
                wt_records.append(
                    {
                        "branch": branch,
                        "path": str(wt_path),
                        "target_path": str(t_dir),
                        "resolved": str(resolved) if resolved is not None else None,
                        "status": "filtered",
                        "size_bytes": None,
                        "age_days": None,
                        "selected": False,
                    }
                )
                continue

            if resolved is not None and (resolved in protected_resolved or resolved in queued_resolved):
                _say(
                    f"  [SHARED] {branch:<22} {'skip':>8}  {loc_str} "
                    "(shared with main/another worktree; skipped)"
                )
                will_rm_shared_wt = (
                    remove_merged_wt
                    and not is_prunable
                    and _is_worktree_merged(cwd, wt, main_ref)
                    and (_is_worktree_dirty(wt_path) is False)
                    and _can_remove_worktree(wt_path, cwd, cur_wt_root)
                )
                if will_rm_shared_wt:
                    rm_wt_candidates.append((wt_path, branch))
                wt_records.append(
                    {
                        "branch": branch,
                        "path": str(wt_path),
                        "target_path": str(t_dir),
                        "resolved": str(resolved),
                        "status": "shared",
                        "size_bytes": None,
                        "age_days": None,
                        "selected": False,
                        "remove_worktree": will_rm_shared_wt,
                    }
                )
                continue

            if scan_path is not None and _is_target_locked(scan_path):
                _say(
                    f"  [BUSY  ] {branch:<22} {'skip':>8}  {loc_str} "
                    "(active Cargo build lock detected — skipped)"
                )
                if resolved is not None:
                    protected_resolved.add(resolved)
                wt_records.append(
                    {
                        "branch": branch,
                        "path": str(wt_path),
                        "target_path": str(t_dir),
                        "resolved": str(resolved) if resolved is not None else None,
                        "status": "busy",
                        "size_bytes": None,
                        "age_days": None,
                        "selected": False,
                    }
                )
                continue

            if is_prunable:
                if merged_only:
                    _say(
                        f"  [KEEP  ] {branch:<22} {'skip':>8}  {loc_str} "
                        "(prunable; skipped under --merged-only)"
                    )
                    if resolved is not None:
                        protected_resolved.add(resolved)
                    wt_records.append(
                        {
                            "branch": branch,
                            "path": str(wt_path),
                            "target_path": str(t_dir),
                            "resolved": str(resolved) if resolved is not None else None,
                            "status": "unmerged",
                            "size_bytes": None,
                            "age_days": None,
                            "selected": False,
                        }
                    )
                    continue
                sz, latest = dir_stats(scan_path)
                age_days = (now - latest) / 86400.0 if latest else float("inf")
                _say(f"  [STALE ] {branch:<22} {fmt_bytes(sz):>8}  age={age_days:.1f}d  {loc_str}")
                if resolved is not None:
                    queued_resolved.add(resolved)
                    raw_candidates.append((t_dir, resolved, is_sym, branch, sz, age_days))
                wt_records.append(
                    {
                        "branch": branch,
                        "path": str(wt_path),
                        "target_path": str(t_dir),
                        "resolved": str(resolved) if resolved is not None else None,
                        "status": "stale",
                        "size_bytes": sz,
                        "age_days": round(age_days, 2) if age_days != float("inf") else None,
                        "selected": resolved is not None,
                    }
                )
                continue

            if include_merged and _is_worktree_merged(cwd, wt, main_ref):
                dirty = _is_worktree_dirty(wt_path)
                if dirty is True:
                    _say(
                        f"  [DIRTY ] {branch:<22} {'skip':>8}  {loc_str} "
                        "(merged, uncommitted changes — skipped)"
                    )
                    if resolved is not None:
                        protected_resolved.add(resolved)
                    wt_records.append(
                        {
                            "branch": branch,
                            "path": str(wt_path),
                            "target_path": str(t_dir),
                            "resolved": str(resolved) if resolved is not None else None,
                            "status": "dirty",
                            "size_bytes": None,
                            "age_days": None,
                            "selected": False,
                        }
                    )
                    continue
                if dirty is False:
                    sz, latest = dir_stats(scan_path)
                    age_days = (now - latest) / 86400.0 if latest else float("inf")
                    will_rm_wt = remove_merged_wt and _can_remove_worktree(wt_path, cwd, cur_wt_root)
                    rm_note = " (will also remove worktree)" if will_rm_wt else ""
                    _say(f"  [MERGED] {branch:<22} {fmt_bytes(sz):>8}  age={age_days:.1f}d  {loc_str}{rm_note}")
                    if resolved is not None:
                        queued_resolved.add(resolved)
                        raw_candidates.append((t_dir, resolved, is_sym, branch, sz, age_days))
                    if will_rm_wt:
                        rm_wt_candidates.append((wt_path, branch))
                    wt_records.append(
                        {
                            "branch": branch,
                            "path": str(wt_path),
                            "target_path": str(t_dir),
                            "resolved": str(resolved) if resolved is not None else None,
                            "status": "merged",
                            "size_bytes": sz,
                            "age_days": round(age_days, 2) if age_days != float("inf") else None,
                            "selected": resolved is not None,
                            "remove_worktree": will_rm_wt,
                        }
                    )
                    continue

            if merged_only:
                _say(
                    f"  [KEEP  ] {branch:<22} {'skip':>8}  {loc_str} "
                    "(unmerged; --merged-only)"
                )
                if resolved is not None:
                    protected_resolved.add(resolved)
                wt_records.append(
                    {
                        "branch": branch,
                        "path": str(wt_path),
                        "target_path": str(t_dir),
                        "resolved": str(resolved) if resolved is not None else None,
                        "status": "unmerged",
                        "size_bytes": None,
                        "age_days": None,
                        "selected": False,
                    }
                )
                continue

            is_stale, sz, latest = dir_stale_scan(scan_path, stale_before)
            age_days = (now - latest) / 86400.0 if latest else float("inf")
            status = "STALE" if is_stale else "ACTIVE"
            size_text = fmt_bytes(sz) if is_stale else "skipped"
            _say(f"  [{status:<6}] {branch:<22} {size_text:>8}  age={age_days:.1f}d  {loc_str}")
            if is_stale and resolved is not None:
                queued_resolved.add(resolved)
                raw_candidates.append((t_dir, resolved, is_sym, branch, sz, age_days))
            elif not is_stale and resolved is not None:
                protected_resolved.add(resolved)
            wt_records.append(
                {
                    "branch": branch,
                    "path": str(wt_path),
                    "target_path": str(t_dir),
                    "resolved": str(resolved) if resolved is not None else None,
                    "status": "stale" if is_stale else "active",
                    "size_bytes": sz if is_stale else None,
                    "age_days": round(age_days, 2) if age_days != float("inf") else None,
                    "selected": is_stale and resolved is not None,
                }
            )

        candidates = [c for c in raw_candidates if c[1] not in protected_resolved]
        deleted_resolved = {c[1] for c in candidates}
        for rec in wt_records:
            if rec["selected"] and rec["resolved"] and Path(rec["resolved"]) in protected_resolved:
                rec["selected"] = False
        for label, scan_path in allowed_entries:
            if scan_path.resolve() not in deleted_resolved:
                _add_retained(label, scan_path)

    if (sweep_hashes or sweep_inc) and not retained_targets and not match_patterns:
        main_target = cargo_root / "target"
        main_target_info = _inspect_target_path(main_target)
        if main_target_info["is_symlink"] and not main_target_info["broken"]:
            _say(
                f"[cargoy gc] Sweep skipped {main_target} -> {main_target_info['resolved']} "
                "(symlinked target; pass --follow-symlinks-under <root> or configure ~/.config/cargoy/config.toml)"
            )

    unlocked_retained: list[tuple[str, Path]] = []
    if sweep_hashes or sweep_inc:
        for wt_label, scan_target in retained_targets:
            if _is_target_locked(scan_target):
                _say(f"[cargoy gc] Sweep skipped {scan_target} (active Cargo build lock detected).")
            else:
                unlocked_retained.append((wt_label, scan_target))

    hash_candidates: list[tuple[str, Path, str, str, Path, int, float]] = []
    if sweep_hashes:
        for wt_label, scan_target in unlocked_retained:
            found_hashes = _scan_stale_build_hashes(
                scan_target, stale_before, include_superseded=sweep_superseded
            )
            for prof, crate, h_path, sz, age_days in found_hashes:
                hash_candidates.append((wt_label, scan_target, prof, crate, h_path, sz, age_days))
        if hash_candidates:
            by_crate: dict[tuple[str, str], list[int]] = {}
            for _, _, prof, crate, _, sz, _ in hash_candidates:
                by_crate.setdefault((prof, crate), []).append(sz)
            total_h_sz = sum(h[5] for h in hash_candidates)
            targets_hit = len({h[1] for h in hash_candidates})
            kind_word = "superseded/stale" if sweep_superseded else "stale"
            _say(
                f"[cargoy gc] Build-hash sweep across {targets_hit} target(s): {len(hash_candidates)} {kind_word} hash dir(s), "
                f"{fmt_bytes(total_h_sz)} across {len(by_crate)} crate(s) (newest hash per unit kept):"
            )
            ranked = sorted(by_crate.items(), key=lambda kv: -sum(kv[1]))
            for (prof, crate), sizes in ranked[:10]:
                _say(f"  [HASH  ] {prof}/build/{crate:<22} {fmt_bytes(sum(sizes)):>8}  ({len(sizes)} {kind_word} hash(es))")
            if len(ranked) > 10:
                _say(f"  ... (+{len(ranked) - 10} more crate(s))")
        elif unlocked_retained:
            msg_suffix = " (including superseded)" if sweep_superseded else f" older than {stale_days}d"
            _say(f"[cargoy gc] Build-hash sweep: no stale per-unit build hashes{msg_suffix}.")

    inc_candidates: list[tuple[str, str, Path, int]] = []
    inc_skipped_reason: str | None = None
    if sweep_inc:
        chain = cargo_config_chain(cargo_root)
        wrapper, _ = _effective_rustc_wrapper(chain)
        ws_wrapper, _ = _effective_workspace_wrapper(chain)
        inc_val, _ = _effective_incremental(chain, cargo_root)
        uses_sccache = _is_sccache(wrapper) or _is_sccache(ws_wrapper)
        if not uses_sccache:
            inc_skipped_reason = "sccache is not active"
            _say(f"[cargoy gc] Incremental sweep skipped: {inc_skipped_reason}.")
        elif inc_val in ("1", "true"):
            inc_skipped_reason = f"incremental is enabled (value={inc_val})"
            _say(f"[cargoy gc] Incremental sweep skipped: {inc_skipped_reason}.")
        else:
            for wt_label, scan_target in unlocked_retained:
                for prof, inc_dir, sz in _scan_stale_incremental_dirs(scan_target):
                    inc_candidates.append((wt_label, prof, inc_dir, sz))
            if inc_candidates:
                total_inc_sz = sum(item[3] for item in inc_candidates)
                _say(
                    f"[cargoy gc] Incremental sweep: {len(inc_candidates)} unused incremental dir(s), "
                    f"{fmt_bytes(total_inc_sz)}:"
                )
                for wt_label, prof, inc_dir, sz in inc_candidates[:10]:
                    _say(f"  [INCR  ] {wt_label:<22} {fmt_bytes(sz):>8}  {prof}/incremental  {inc_dir}")
                if len(inc_candidates) > 10:
                    _say(f"  ... (+{len(inc_candidates) - 10} more dir(s))")
            elif unlocked_retained:
                _say("[cargoy gc] Incremental sweep: no unused incremental dirs found.")

    reclaimable = (
        sum(c[4] for c in candidates)
        + sum(h[5] for h in hash_candidates)
        + sum(ic[3] for ic in inc_candidates)
    )

    def _build_payload(
        ok: bool,
        reclaimed_bytes: int,
        failed_count: int,
        actual_freed: int | None,
        removed_wt_list: list[str],
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": SCHEMA_GC,
            "ok": ok,
            "repo": str(cwd),
            "apply": bool(args.apply),
            "stale_days": stale_days,
            "reclaimable_bytes": reclaimable,
            "reclaimed_bytes": reclaimed_bytes,
            "actual_disk_freed_bytes": actual_freed,
            "failed": failed_count,
            "prunable_count": len(prunable),
            "worktrees": wt_records,
            "build_hashes": [
                {
                    "worktree": wt_label,
                    "profile": prof,
                    "crate": crate,
                    "path": str(h_path),
                    "size_bytes": sz,
                    "age_days": round(age_days, 2) if age_days != float("inf") else None,
                }
                for wt_label, _, prof, crate, h_path, sz, age_days in hash_candidates
            ],
            "incremental_dirs": [
                {
                    "worktree": wt_label,
                    "profile": prof,
                    "path": str(inc_dir),
                    "size_bytes": sz,
                }
                for wt_label, prof, inc_dir, sz in inc_candidates
            ],
            "removed_worktrees": removed_wt_list,
            "removed_worktree_count": len(removed_wt_list),
        }
        if inc_skipped_reason:
            payload["incremental_skipped_reason"] = inc_skipped_reason
        return payload

    if not candidates and not hash_candidates and not inc_candidates and not rm_wt_candidates:
        if emit and worktrees:
            print("[cargoy gc] Nothing stale to clean.")
            if not include_merged and has_secondary_targets:
                print("[cargoy gc] Tip: pass `--merged` to also reclaim clean worktrees whose branch is already merged.")
            _prune_hint(len(prunable))
        return _build_payload(True, 0, 0, None, [])

    if not args.apply:
        if emit:
            parts: list[str] = []
            if candidates:
                parts.append(f"{len(candidates)} worktree(s)")
            if hash_candidates:
                parts.append(f"{len(hash_candidates)} build-hash dir(s)")
            if inc_candidates:
                parts.append(f"{len(inc_candidates)} incremental dir(s)")
            if rm_wt_candidates:
                parts.append(f"{len(rm_wt_candidates)} worktree dir(s) to remove")
            print(f"\n[cargoy gc] Dry-run: would reclaim {fmt_bytes(reclaimable)} across {' and '.join(parts)}. Pass `--apply` to delete.")
            _prune_hint(len(prunable))
        return _build_payload(True, 0, 0, None, [str(p) for p, _ in rm_wt_candidates])

    vol_before: dict[int, tuple[Path, int]] = {}
    if measure_disk:
        measure_paths = (
            [c[1].parent for c in candidates]
            + [h[4].parent for h in hash_candidates]
            + [ic[2].parent for ic in inc_candidates]
            + [p.parent for p, _ in rm_wt_candidates]
            + [cwd]
        )
        vol_before = _measure_volumes_free(measure_paths)

    reclaimed = 0
    failed = 0

    def _on_rm_error(func: Any, rm_path: str, _exc: Any) -> None:
        try:
            os.chmod(rm_path, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            raise
        func(rm_path)

    def _delete_tree(path: Path, label: str) -> bool:
        rm_target = _win_long_path(path)
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(rm_target, onexc=_on_rm_error)
            else:
                shutil.rmtree(rm_target, onerror=_on_rm_error)
        except OSError as exc:
            lock_hint = ""
            if sys.platform == "win32" and getattr(exc, "winerror", None) in (5, 32):
                lock_hint = " (file in use — close rust-analyzer / IDE / running build or check antivirus)"
            _say(f"  FAILED  {label}: {exc}{lock_hint}")
            return False
        if path.exists():
            _say(f"  FAILED  {label}: still exists after removal")
            return False
        return True

    for link_or_dir, delete_path, is_symlink, branch, sz, _ in candidates:
        if is_symlink:
            if _is_link_or_junction(delete_path) or not _is_under_allowed_roots(delete_path, allowed_roots):
                _say(f"  skipped {link_or_dir} -> {delete_path} ({branch}): outside allowlist or became a symlink")
                failed += 1
                continue
            if not _delete_tree(delete_path, f"{delete_path} ({branch})"):
                failed += 1
                continue
            if _is_link_or_junction(link_or_dir):
                try:
                    _unlink_dir_link(link_or_dir)
                except OSError as exc:
                    _say(f"  WARN    {link_or_dir} ({branch}): target deleted but failed to unlink link: {exc}")
                    failed += 1
                    continue
            reclaimed += sz
            _say(f"  removed {delete_path} (unlinked {link_or_dir}, {branch}, {fmt_bytes(sz)})")
            continue

        if _is_link_or_junction(link_or_dir):
            _say(f"  skipped {link_or_dir} ({branch}): became a symlink")
            failed += 1
            continue
        if not _delete_tree(link_or_dir, f"{link_or_dir} ({branch})"):
            failed += 1
            continue
        reclaimed += sz
        _say(f"  removed {link_or_dir} ({branch}, {fmt_bytes(sz)})")

    removed_hashes = 0
    for _, _, _, _, h_path, sz, _ in hash_candidates:
        if _is_link_or_junction(h_path):
            _say(f"  skipped {h_path}: became a symlink")
            failed += 1
            continue
        if not _delete_tree(h_path, str(h_path)):
            failed += 1
            continue
        reclaimed += sz
        removed_hashes += 1
    if removed_hashes:
        _say(f"  removed {removed_hashes} stale build-hash dir(s)")

    removed_inc = 0
    for _, _, inc_dir, sz in inc_candidates:
        if _is_link_or_junction(inc_dir):
            _say(f"  skipped {inc_dir}: became a symlink")
            failed += 1
            continue
        if not _delete_tree(inc_dir, str(inc_dir)):
            failed += 1
            continue
        reclaimed += sz
        removed_inc += 1
    if removed_inc:
        _say(f"  removed {removed_inc} unused incremental dir(s)")

    removed_worktrees: list[str] = []
    for wt_path, branch in rm_wt_candidates:
        rc, out, err = run_cmd_capture(["git", "worktree", "remove", str(wt_path)], cwd=cwd)
        if rc == 0:
            removed_worktrees.append(str(wt_path))
            _say(f"  removed worktree {wt_path} ({branch})")
        else:
            detail = (err or out).strip().splitlines()
            _say(f"  FAILED  git worktree remove {wt_path} ({branch}): {detail[0] if detail else f'rc={rc}'}")
            failed += 1

    if getattr(args, "prune", False):
        rc, out, err = run_cmd_capture(["git", "worktree", "prune"], cwd=cwd)
        if rc == 0:
            _say("[cargoy gc] Ran `git worktree prune` (stale worktree metadata removed).")
        else:
            detail = (err or out).strip().splitlines()
            _say(f"[cargoy gc] WARN: `git worktree prune` failed (rc={rc}): {detail[0] if detail else ''}")
            failed += 1
    elif prunable and emit:
        _prune_hint(len(prunable))

    actual_freed = _calc_actual_disk_freed(vol_before) if measure_disk else None
    if emit:
        if actual_freed is not None:
            summary = f"[cargoy gc] Reclaimed {fmt_bytes(reclaimed)} (actual disk freed: {fmt_bytes(actual_freed)})."
            if sys.platform == "darwin" and reclaimed > 0 and actual_freed < reclaimed * 0.7:
                summary += " (APFS clones share blocks until all copies are removed)"
        else:
            summary = f"[cargoy gc] Reclaimed {fmt_bytes(reclaimed)}."
        if removed_worktrees:
            summary += f" Removed {len(removed_worktrees)} merged worktree(s)."
        if failed:
            summary += f" {failed} operation(s) failed."
        print(summary)

    return _build_payload(failed == 0, reclaimed, failed, actual_freed, removed_worktrees)


def cmd_gc(args: argparse.Namespace) -> int:
    user_cfg = _load_user_config()
    out_fmt = getattr(args, "format", "text")
    is_json = out_fmt == "json"
    cli_scan_roots = getattr(args, "scan_roots", None) or []
    use_all = bool(getattr(args, "all", False))

    if not cli_scan_roots and not use_all:
        res = _run_gc_single(
            Path(args.dir).resolve(),
            args,
            user_cfg,
            emit=not is_json,
            measure_disk=True,
        )
        if is_json:
            payload = dict(res)
            payload.pop("repo", None)
            print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        return 1 if res["failed"] else 0

    raw_roots = list(cli_scan_roots) if cli_scan_roots else list(user_cfg.get("scan_roots") or [])
    if use_all and not raw_roots:
        msg = "No `scan_roots` configured in ~/.config/cargoy/config.toml (`[gc] scan_roots = [...]`); pass `--scan-root PATH`."
        if is_json:
            print(
                json.dumps(
                    {
                        "schema": SCHEMA_GC,
                        "ok": False,
                        "multi_repo": True,
                        "error": msg,
                        "repos": [],
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
        else:
            print(f"[cargoy gc] ERROR: {msg}", file=sys.stderr)
        return 1

    scan_paths = [Path(p).expanduser().resolve() for p in raw_roots]
    repos = _discover_repos_under_roots(scan_paths)
    if not repos:
        if is_json:
            print(
                json.dumps(
                    {
                        "schema": SCHEMA_GC,
                        "ok": True,
                        "multi_repo": True,
                        "apply": bool(args.apply),
                        "reclaimable_bytes": 0,
                        "reclaimed_bytes": 0,
                        "actual_disk_freed_bytes": None,
                        "removed_worktree_count": 0,
                        "failed": 0,
                        "repos": [],
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
        else:
            print("[cargoy gc] No Rust repositories found under scan root(s).")
        return 0

    allowed_roots = _merge_allowed_symlink_roots(getattr(args, "follow_symlinks_under", None), user_cfg)
    vol_before = (
        _measure_volumes_free([r / "target" for r in repos] + repos + allowed_roots)
        if args.apply
        else {}
    )

    repo_results: list[dict[str, Any]] = []
    for repo in repos:
        if not is_json:
            print(f"\n=== {repo} ===")
        res = _run_gc_single(repo, args, user_cfg, emit=not is_json, measure_disk=False)
        repo_results.append(res)

    total_reclaimable = sum(r["reclaimable_bytes"] for r in repo_results)
    total_reclaimed = sum(r["reclaimed_bytes"] for r in repo_results)
    total_failed = sum(r["failed"] for r in repo_results)
    total_rm_wt = sum(r["removed_worktree_count"] for r in repo_results)
    actual_freed = _calc_actual_disk_freed(vol_before) if args.apply else None

    if is_json:
        print(
            json.dumps(
                {
                    "schema": SCHEMA_GC,
                    "ok": total_failed == 0,
                    "multi_repo": True,
                    "apply": bool(args.apply),
                    "reclaimable_bytes": total_reclaimable,
                    "reclaimed_bytes": total_reclaimed,
                    "actual_disk_freed_bytes": actual_freed,
                    "removed_worktree_count": total_rm_wt,
                    "failed": total_failed,
                    "repos": repo_results,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
    else:
        if args.apply:
            msg = f"\n[cargoy gc] Total across {len(repos)} repo(s): reclaimed {fmt_bytes(total_reclaimed)}"
            if actual_freed is not None:
                msg += f" (actual disk freed: {fmt_bytes(actual_freed)})"
                if sys.platform == "darwin" and total_reclaimed > 0 and actual_freed < total_reclaimed * 0.7:
                    msg += " [APFS clones share blocks until all copies are removed]"
            if total_rm_wt:
                msg += f", removed {total_rm_wt} merged worktree(s)"
            if total_failed:
                msg += f", {total_failed} operation(s) failed"
            print(msg + ".")
        else:
            msg = f"\n[cargoy gc] Total across {len(repos)} repo(s): dry-run would reclaim {fmt_bytes(total_reclaimable)}"
            if total_rm_wt:
                msg += f", {total_rm_wt} worktree dir(s) to remove"
            print(msg + ". Pass `--apply` to delete.")

    return 1 if total_failed else 0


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
    p_doc.add_argument(
        "--format",
        choices=["text", "json"],
        default="text",
        help="Output format (default: text; json emits schema cargoy.doctor/1).",
    )
    p_doc.add_argument(
        "--sizes",
        action="store_true",
        help="Compute recursive target/ sizes across worktrees (slower on external/USB disks).",
    )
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
    p_init.add_argument(
        "--linker",
        choices=["auto", "default", "msvc", "lld-link", "rust-lld", "mold", "lld"],
        default="auto",
        help="Linker preset override (default: auto; Windows MSVC keeps link.exe by default unless lld-link/rust-lld is passed).",
    )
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
    p_setup.add_argument(
        "--check",
        action="store_true",
        help="Check whether agent guide files have an up-to-date cargoy block without modifying files (exits 1 if missing/outdated).",
    )
    p_setup.set_defaults(func=cmd_setup)

    # check / build / clippy / test / nextest
    for name, desc in (
        ("check", "Run `cargo check` with AI-compressed diagnostics (extra args forwarded to cargo)."),
        ("build", "Run `cargo build` with AI-compressed diagnostics (extra args forwarded to cargo)."),
        ("clippy", "Run `cargo clippy` with AI-compressed diagnostics (extra args forwarded to cargo)."),
        ("test", "Run `cargo test` with AI-compressed diagnostics + concise test summary (use --no-run for compile-only)."),
        ("nextest", "Run `cargo nextest run` with AI-compressed diagnostics + concise summary (extra args forwarded to nextest)."),
    ):
        pw = sub.add_parser(name, help=desc, allow_abbrev=False)
        pw.add_argument(
            "--dir",
            default=".",
            help="Project directory (default: .); discovers subdirectory Cargo workspaces automatically.",
        )
        pw.add_argument("--format", choices=["ai", "json"], default="ai", help="Output format (default: ai).")
        pw.add_argument("--max-errors", type=int, default=10, help="Max root errors to emit (default: 10).")
        pw.add_argument("--include-warnings", action="store_true", help="Show warnings even when errors exist.")
        pw.add_argument(
            "--no-cascade-fold",
            action="store_true",
            help="Disable folding downstream errors into a preceding root cause in the same file.",
        )
        pw.add_argument("--no-stats", action="store_true", help="Omit byte/token compression stats.")
        pw.add_argument(
            "--timeout",
            type=float,
            default=None,
            help="Abort cargo after N seconds and flush diagnostics collected so far.",
        )
        pw.add_argument(
            "--heartbeat",
            type=float,
            default=30.0,
            help="Emit a single-line stderr heartbeat after N silent seconds (0 disables; default: 30).",
        )
        pw.add_argument(
            "--quiet",
            action="store_true",
            help="Suppress live stderr file-lock alerts and heartbeat progress lines.",
        )
        pw.add_argument("--stdin", action="store_true", help="Read `cargo --message-format=json` stream from stdin.")
        pw.set_defaults(func=lambda a, _n=name: cmd_cargo_wrap(_n, a))

    # gc
    p_gc = sub.add_parser("gc", help="Inspect and prune stale target/ directories across git worktrees.")
    p_gc.add_argument("--dir", default=".", help="Repository directory (default: .)")
    p_gc.add_argument(
        "--stale-days",
        type=float,
        default=None,
        help="Stale age threshold in days (default: user config or 3.0).",
    )
    p_gc.add_argument(
        "--format",
        choices=["text", "json"],
        default="text",
        help="Output format (default: text; json emits schema cargoy.gc/1).",
    )
    p_gc.add_argument("--apply", action="store_true", help="Actually delete stale worktree target/ dirs.")
    p_gc.add_argument(
        "--merged",
        action="store_true",
        help="Also reclaim clean secondary worktree targets whose branch/HEAD is already merged into the main worktree.",
    )
    p_gc.add_argument(
        "--merged-only",
        action="store_true",
        help="Select ONLY clean merged secondary worktree targets (never stale unmerged worktrees or prunable entries).",
    )
    p_gc.add_argument(
        "--match",
        action="append",
        dest="match_patterns",
        default=None,
        help="Filter secondary worktrees (and build-hash/incremental sweeps) by glob or substring against branch, worktree path, or target path (repeatable).",
    )
    p_gc.add_argument(
        "--sizes",
        action="store_true",
        help="Compute recursive target/ size for the main worktree too (skipped by default for speed).",
    )
    p_gc.add_argument(
        "--sweep-build-hashes",
        action="store_true",
        help="Scan Cargo 1.100 per-crate build hash dirs under retained worktree targets (target/<profile>/build/<crate>/<hash>) and prune stale older hashes (keeping newest per unit).",
    )
    p_gc.add_argument(
        "--superseded",
        action="store_true",
        help="Implies --sweep-build-hashes; immediately prune older hashes for any compilation unit with >1 hash regardless of --stale-days (keeping newest per unit).",
    )
    p_gc.add_argument(
        "--sweep-incremental",
        action="store_true",
        help="Clean unused target/<profile>/incremental/ directories when sccache is active (and incremental is not explicitly enabled).",
    )
    p_gc.add_argument(
        "--remove-merged-worktrees",
        action="store_true",
        help="Implies --merged; with --apply, also remove clean merged secondary worktree directories via `git worktree remove` (never --force, never main or cwd's worktree).",
    )
    p_gc.add_argument(
        "--scan-root",
        action="append",
        dest="scan_roots",
        default=None,
        help="Discover and run gc across all Rust repositories under PATH (repeatable).",
    )
    p_gc.add_argument(
        "--all",
        action="store_true",
        help="Discover and run gc across all Rust repositories under `[gc] scan_roots` in ~/.config/cargoy/config.toml.",
    )
    p_gc.add_argument(
        "--follow-symlinks-under",
        action="append",
        dest="follow_symlinks_under",
        default=None,
        help="Allow gc to scan and delete symlinked target/ directories resolving strictly under PATH (repeatable; also via CARGOY_FOLLOW_SYMLINKS_UNDER or ~/.config/cargoy/config.toml).",
    )
    p_gc.add_argument(
        "--prune",
        action="store_true",
        help="With --apply, also run `git worktree prune` to drop metadata for missing worktree dirs.",
    )
    p_gc.set_defaults(func=cmd_gc)

    return p


def _configure_stdio() -> None:
    """Prevent UnicodeEncodeError on non-UTF-8 Windows consoles (e.g. GBK/CP936)."""
    if sys.platform != "win32":
        return
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    known_cmds = ("doctor", "init", "setup", "check", "build", "clippy", "test", "nextest", "gc")
    if raw_argv and not raw_argv[0].startswith("-") and raw_argv[0] not in known_cmds:
        matches = difflib.get_close_matches(raw_argv[0], known_cmds, n=1, cutoff=0.55)
        if matches:
            print(f"[cargoy] hint: did you mean `{matches[0]}`?", file=sys.stderr)
    args, extras = parser.parse_known_args(raw_argv)
    had_ddash = "--" in raw_argv
    if args.command in ("check", "build", "clippy", "test", "nextest"):
        if args.command in ("check", "build") and extras and extras[0] == "--":
            extras = extras[1:]
        args.cargo_args = list(extras)
        args.had_ddash = ("--" in extras) or (had_ddash and args.command in ("check", "build"))
    elif extras:
        parser.error("unrecognized arguments: " + " ".join(extras))
    else:
        args.cargo_args = []
        args.had_ddash = False
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
