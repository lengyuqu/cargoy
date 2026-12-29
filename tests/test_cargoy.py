"""Unit tests for cargoy (stdlib unittest, no third-party dependencies)."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

import cargoy


def compiler_message(
    *,
    level: str = "error",
    message: str = "mismatched types",
    code: str = "E0308",
    file: str = "src/main.rs",
    line: int = 4,
    col: int = 21,
    label: str = "expected `String`, found `i32`",
    snippet: str = "    let v: String = a::x();",
    fix: str | None = None,
    child_message: str = "try using a conversion method",
) -> str:
    spans = [
        {
            "is_primary": True,
            "file_name": file,
            "line_start": line,
            "column_start": col,
            "label": label,
            "text": [{"text": snippet}],
        }
    ]
    children = []
    if fix is not None:
        children = [
            {
                "level": "help",
                "message": child_message,
                "spans": [
                    {
                        "suggested_replacement": fix,
                        "suggestion_applicability": "MaybeIncorrect",
                    }
                ],
            }
        ]
    msg = {
        "level": level,
        "message": message,
        "code": {"code": code},
        "spans": spans,
        "children": children,
    }
    return json.dumps({"reason": "compiler-message", "message": msg})


class CompressionTests(unittest.TestCase):
    def test_message_includes_span_label_and_fix_context(self) -> None:
        res = cargoy.compress_cargo_json_stream(
            [compiler_message(fix=".to_string()")]
        )
        self.assertFalse(res["ok"])
        self.assertEqual(len(res["errors"]), 1)
        diag = res["errors"][0]
        self.assertEqual(
            diag.message,
            "mismatched types: expected `String`, found `i32`",
        )
        self.assertEqual(
            diag.fix,
            "try using a conversion method: .to_string() (MaybeIncorrect)",
        )

    def test_distinct_messages_are_not_folded(self) -> None:
        lines = [
            compiler_message(line=4, label="expected `String`, found `i32`"),
            compiler_message(line=5, label="expected `bool`, found `i32`"),
            compiler_message(line=6, label="expected `u8`, found `i32`"),
        ]
        res = cargoy.compress_cargo_json_stream(lines)
        self.assertEqual(len(res["errors"]), 3)
        self.assertEqual(res["folded_cascades"], 0)
        self.assertEqual({d.line for d in res["errors"]}, {4, 5, 6})

    def test_identical_messages_fold_with_line_hints(self) -> None:
        lines = [
            compiler_message(line=4),
            compiler_message(line=5),
        ]
        res = cargoy.compress_cargo_json_stream(lines)
        self.assertEqual(len(res["errors"]), 1)
        self.assertEqual(res["folded_cascades"], 1)
        self.assertEqual(res["errors"][0].folded_count, 1)
        self.assertEqual(res["errors"][0].extra_lines, [5])

    def test_exact_duplicates_are_dropped(self) -> None:
        res = cargoy.compress_cargo_json_stream(
            [compiler_message(), compiler_message()]
        )
        self.assertEqual(len(res["errors"]), 1)
        self.assertEqual(res["dupes_dropped"], 1)

    def test_warnings_hidden_until_errors_resolved(self) -> None:
        lines = [
            compiler_message(
                level="warning",
                message="unused variable: `x`",
                code="unused_variables",
                label=None,
                line=2,
                col=9,
                snippet="    let x = 1;",
            ),
            compiler_message(),
        ]
        res = cargoy.compress_cargo_json_stream(lines)
        self.assertEqual(len(res["errors"]), 1)
        self.assertEqual(res["warnings"], [])
        self.assertEqual(res["hidden_warnings"], 1)

        res = cargoy.compress_cargo_json_stream(lines, include_warnings=True)
        self.assertEqual(len(res["warnings"]), 1)

    def test_root_cause_priority_sorts_unresolved_imports_first(self) -> None:
        lines = [
            # Line 1 is before the root cause at line 3, so cascade folding does not apply
            # here and the sort order itself can be asserted.
            compiler_message(code="E0308", line=1),
            compiler_message(
                code="E0432",
                message="unresolved import `foo`",
                label=None,
                line=3,
            ),
        ]
        res = cargoy.compress_cargo_json_stream(lines)
        self.assertEqual(res["errors"][0].code, "E0432")
        self.assertEqual(res["errors"][1].code, "E0308")


class PresetTests(unittest.TestCase):
    def test_local_fast_neutralizes_inherited_wrapper(self) -> None:
        content = cargoy.generate_config_toml("local-fast", "macos")
        self.assertIn('rustc-wrapper = ""', content)
        self.assertIn('CARGO_INCREMENTAL = "1"', content)
        self.assertIn('split-debuginfo = "unpacked"', content)

    def test_multi_worktree_disables_incremental(self) -> None:
        content = cargoy.generate_config_toml("multi-worktree", "linux")
        self.assertIn("rustc-wrapper = ", content)
        self.assertIn('CARGO_INCREMENTAL = "0"', content)

    def test_linux_preset_never_uses_mold_without_detection(self) -> None:
        # With no mold/clang mocked in, fallback text must not emit an active mold
        # `rustflags` entry (it is only a comment when tools are missing).
        with mock.patch("cargoy.shutil.which", return_value=None):
            content = cargoy.generate_config_toml("local-fast", "linux")
        self.assertNotIn("fuse-ld=mold", "\n".join(
            line for line in content.splitlines() if not line.lstrip().startswith("#")
        ))
        self.assertIn("[profile.dev]", content)


class TestArgSplitTests(unittest.TestCase):
    def test_cargo_and_harness_args_are_split(self) -> None:
        cargo_args, harness_args = cargoy._split_test_args(
            ["--no-run", "--nocapture", "--exact", "my_test"], had_ddash=False
        )
        self.assertEqual(cargo_args, ["--no-run"])
        self.assertEqual(harness_args, ["--nocapture", "--exact", "my_test"])

    def test_explicit_double_dash_forces_harness(self) -> None:
        cargo_args, harness_args = cargoy._split_test_args(
            ["--nocapture"], had_ddash=True
        )
        self.assertEqual(cargo_args, [])
        self.assertEqual(harness_args, ["--nocapture"])


class ConfigChainTests(unittest.TestCase):
    def test_effective_wrapper_and_incremental_follow_project_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / ".cargo"
            cfg_dir.mkdir()
            cfg = cfg_dir / "config.toml"
            cfg.write_text(
                '[build]\nrustc-wrapper = "sccache"\n\n[env]\nCARGO_INCREMENTAL = "1"\n',
                encoding="utf-8",
            )
            env = {
                "CARGO_HOME": str(root / "cargo_home"),
                "RUSTC_WRAPPER": "",
                "CARGO_INCREMENTAL": "",
            }
            # Empty-string env values still count as present; remove them explicitly.
            env_patch = {k: v for k, v in env.items() if k.startswith("CARGO")}
            with mock.patch.dict(os.environ, env_patch, clear=False):
                os.environ.pop("RUSTC_WRAPPER", None)
                os.environ.pop("CARGO_INCREMENTAL", None)
                chain = cargoy.cargo_config_chain(root)
                wrapper, wrapper_src = cargoy._effective_rustc_wrapper(chain)
                inc, inc_src = cargoy._effective_incremental(chain, root)
            self.assertEqual(chain[0].path.resolve(), cfg.resolve())
            self.assertEqual(wrapper, "sccache")
            self.assertEqual(Path(wrapper_src).resolve(), cfg.resolve())
            self.assertEqual(inc, "1")
            self.assertIn("[env]", inc_src)

    def test_env_overrides_project_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".cargo").mkdir()
            (root / ".cargo" / "config.toml").write_text(
                '[env]\nCARGO_INCREMENTAL = "1"\n', encoding="utf-8"
            )
            with mock.patch.dict(
                os.environ,
                {"CARGO_HOME": str(root / "cargo_home"), "CARGO_INCREMENTAL": "0"},
                clear=False,
            ):
                chain = cargoy.cargo_config_chain(root)
                inc, inc_src = cargoy._effective_incremental(chain, root)
            self.assertEqual(inc, "0")
            self.assertEqual(inc_src, "env CARGO_INCREMENTAL")


class DirStatsTests(unittest.TestCase):
    def test_dir_stats_never_follows_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real"
            real.mkdir()
            (real / "a.bin").write_bytes(b"x" * 10)
            (real / "sub").mkdir()
            (real / "sub" / "b.bin").write_bytes(b"y" * 5)
            link = root / "link"
            link.symlink_to(real, target_is_directory=True)

            size, latest = cargoy.dir_stats(real)
            self.assertEqual(size, 15)
            self.assertGreater(latest, 0.0)
            self.assertEqual(cargoy.dir_stats(link), (0, 0.0))


class VersionContractTests(unittest.TestCase):
    def test_version_matches_skill_metadata_and_pyproject_is_dynamic(self) -> None:
        repo = Path(__file__).resolve().parent.parent
        skill = (repo / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn(f'version: "{cargoy.VERSION}"', skill)
        with (repo / "pyproject.toml").open("rb") as f:
            pyproject = tomllib.load(f)
        self.assertIn("version", pyproject["project"].get("dynamic", []))
        self.assertNotIn("version", pyproject["project"])
        self.assertEqual(
            pyproject["tool"]["setuptools"]["dynamic"]["version"]["attr"],
            "cargoy.VERSION",
        )


class ProfileIncrementalTests(unittest.TestCase):
    def _resolve(self, root: Path) -> tuple[str, str]:
        env = {"CARGO_HOME": str(root / "cargo_home")}
        resolved_root = root.resolve()
        with mock.patch.dict(os.environ, env, clear=False):
            for key in ("RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "CARGO_INCREMENTAL"):
                os.environ.pop(key, None)
            chain = [
                s
                for s in cargoy.cargo_config_chain(root)
                if s.path.resolve().is_relative_to(resolved_root)
            ]
            return cargoy._effective_incremental(chain, root)

    def test_profile_incremental_in_config_toml_is_honored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".cargo").mkdir()
            cfg = root / ".cargo" / "config.toml"
            cfg.write_text("[profile.dev]\nincremental = false\n", encoding="utf-8")
            inc, inc_src = self._resolve(root)
            self.assertEqual(inc, "0")
            self.assertIn("[profile.dev].incremental", inc_src)
            self.assertEqual(Path(inc_src.split(" [")[0]).resolve(), cfg.resolve())

    def test_manifest_profile_overrides_config_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".cargo").mkdir()
            (root / ".cargo" / "config.toml").write_text(
                "[profile.dev]\nincremental = false\n", encoding="utf-8"
            )
            manifest = root / "Cargo.toml"
            manifest.write_text(
                '[package]\nname = "t"\nversion = "0.1.0"\n\n[profile.dev]\nincremental = true\n',
                encoding="utf-8",
            )
            inc, inc_src = self._resolve(root)
            self.assertEqual(inc, "1")
            self.assertEqual(Path(inc_src.split(" [")[0]).resolve(), manifest.resolve())

    def test_config_env_incremental_overrides_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".cargo").mkdir()
            (root / ".cargo" / "config.toml").write_text(
                '[env]\nCARGO_INCREMENTAL = "1"\n\n[profile.dev]\nincremental = false\n',
                encoding="utf-8",
            )
            inc, inc_src = self._resolve(root)
            self.assertEqual(inc, "1")
            self.assertTrue(inc_src.endswith("[env]"))

    def test_workspace_wrapper_resolution(self) -> None:
        with mock.patch.dict(os.environ, {"RUSTC_WORKSPACE_WRAPPER": "sccache"}, clear=False):
            wrapper, src = cargoy._effective_workspace_wrapper([])
        self.assertEqual(wrapper, "sccache")
        self.assertEqual(src, "env RUSTC_WORKSPACE_WRAPPER")


class InitSafetyTests(unittest.TestCase):
    def _run_init(self, root: Path, *, force: bool = False) -> tuple[int, str, str]:
        args = argparse.Namespace(
            profile="local-fast", os="macos", dir=str(root), write=True, force=force
        )
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cargoy.cmd_init(args)
        return rc, out.getvalue(), err.getvalue()

    def test_refuses_to_overwrite_user_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".cargo").mkdir()
            cfg = root / ".cargo" / "config.toml"
            original = '[source.crates-io]\nreplace-with = "rsproxy"\n'
            cfg.write_text(original, encoding="utf-8")
            rc, _, err = self._run_init(root)
            self.assertEqual(rc, 1)
            self.assertIn("refusing to overwrite", err)
            self.assertEqual(cfg.read_text(encoding="utf-8"), original)
            self.assertFalse((root / ".cargo" / "config.toml.bak").exists())

    def test_force_overwrites_with_backup_and_keeps_earlier_backups(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".cargo").mkdir()
            cfg = root / ".cargo" / "config.toml"
            original = '[source.crates-io]\nreplace-with = "rsproxy"\n'
            cfg.write_text(original, encoding="utf-8")
            rc, _, _ = self._run_init(root, force=True)
            self.assertEqual(rc, 0)
            self.assertIn("# Generated by cargoy", cfg.read_text(encoding="utf-8"))
            bak = root / ".cargo" / "config.toml.bak"
            self.assertTrue(bak.exists())
            self.assertEqual(bak.read_text(encoding="utf-8"), original)
            rc, _, _ = self._run_init(root)
            self.assertEqual(rc, 0)
            backups = sorted((root / ".cargo").glob("config.toml.bak*"))
            self.assertGreaterEqual(len(backups), 2)
            self.assertEqual(bak.read_text(encoding="utf-8"), original)


class PresetPortabilityTests(unittest.TestCase):
    def test_multi_worktree_does_not_embed_absolute_sccache_path(self) -> None:
        with mock.patch("cargoy.shutil.which", return_value="/opt/homebrew/bin/sccache"):
            content = cargoy.generate_config_toml("multi-worktree", "macos")
        self.assertIn('rustc-wrapper = "sccache"', content)
        self.assertNotIn("/opt/homebrew/bin/sccache", content)


class ContextAndCascadeTests(unittest.TestCase):
    def test_caret_context_and_related_span_labels(self) -> None:
        msg = json.loads(compiler_message(line=4, col=21))
        primary = msg["message"]["spans"][0]
        primary["highlight_start"] = 21
        primary["highlight_end"] = 27
        primary["text"] = [
            {"text": "    let v: String = a::x();", "highlight_start": 21, "highlight_end": 27},
            {"text": "        .to_string()", "highlight_start": 1, "highlight_end": 1},
        ]
        msg["message"]["spans"].append(
            {
                "is_primary": False,
                "file_name": "src/main.rs",
                "line_start": 4,
                "column_start": 12,
                "label": "expected due to this",
                "text": [],
            }
        )
        res = cargoy.compress_cargo_json_stream([json.dumps(msg)])
        diag = res["errors"][0]
        self.assertEqual(diag.snippet, "let v: String = a::x();")
        self.assertEqual(diag.caret, " " * 16 + "^^^^^^")
        self.assertEqual(diag.context, [".to_string()"])
        self.assertEqual(diag.related, ["L4: expected due to this"])
        d = diag.to_dict()
        self.assertEqual(d["caret"], diag.caret)
        self.assertEqual(d["context"], diag.context)
        self.assertEqual(d["related"], diag.related)

    def test_message_is_truncated(self) -> None:
        res = cargoy.compress_cargo_json_stream(
            [compiler_message(message="x" * 500, label=None)]
        )
        diag = res["errors"][0]
        self.assertEqual(len(diag.message), cargoy.MAX_MESSAGE_CHARS)
        self.assertTrue(diag.message.endswith("..."))

    def test_same_line_different_columns_stay_separate(self) -> None:
        lines = [
            compiler_message(line=4, col=5),
            compiler_message(line=4, col=25),
        ]
        res = cargoy.compress_cargo_json_stream(lines)
        self.assertEqual(len(res["errors"]), 2)
        self.assertEqual(res["dupes_dropped"], 0)
        self.assertEqual(res["folded_cascades"], 0)

    def test_downstream_symptoms_fold_into_preceding_root_cause(self) -> None:
        lines = [
            compiler_message(
                code="E0432",
                message="unresolved import `missing`",
                file="src/lib.rs",
                line=2,
                col=5,
                label=None,
                snippet="use missing::Thing;",
            ),
            compiler_message(
                code="E0599",
                message="no method named `foo` found for struct `Thing`",
                file="src/lib.rs",
                line=20,
                col=9,
                label=None,
                snippet="thing.foo();",
            ),
            compiler_message(
                code="E0308",
                message="mismatched types",
                file="src/lib.rs",
                line=25,
                col=9,
                label="expected `i32`, found `&str`",
                snippet="let n: i32 = s;",
            ),
        ]
        res = cargoy.compress_cargo_json_stream(lines)
        self.assertEqual(len(res["errors"]), 1)
        root = res["errors"][0]
        self.assertEqual(root.code, "E0432")
        self.assertEqual(root.downstream, [("E0599", 20), ("E0308", 25)])
        self.assertEqual(res["folded_cascades"], 2)
        self.assertEqual(
            root.to_dict()["downstream"],
            [{"code": "E0599", "line": 20}, {"code": "E0308", "line": 25}],
        )

        res_no_fold = cargoy.compress_cargo_json_stream(lines, fold_cascades=False)
        self.assertEqual(len(res_no_fold["errors"]), 3)
        self.assertEqual(res_no_fold["folded_cascades"], 0)

    def test_no_cascade_fold_before_root_or_across_files(self) -> None:
        lines = [
            compiler_message(code="E0308", file="src/lib.rs", line=1),
            compiler_message(
                code="E0432",
                message="unresolved import `missing`",
                file="src/lib.rs",
                line=5,
                label=None,
            ),
            compiler_message(
                code="E0599",
                message="no method named `foo` found for struct `Thing`",
                file="src/other.rs",
                line=50,
                label=None,
            ),
        ]
        res = cargoy.compress_cargo_json_stream(lines)
        self.assertEqual(len(res["errors"]), 3)
        self.assertEqual(res["folded_cascades"], 0)

    def test_diagnostic_bytes_exclude_non_diagnostic_cargo_json(self) -> None:
        artifact = json.dumps({"reason": "compiler-artifact", "filenames": ["x" * 500]})
        diag_line = compiler_message()
        res = cargoy.compress_cargo_json_stream([artifact, diag_line])
        self.assertGreater(res["raw_bytes"], res["raw_diagnostic_bytes"])
        self.assertEqual(res["raw_diagnostic_bytes"], len(diag_line.encode("utf-8")))


class StderrRootErrorTests(unittest.TestCase):
    def test_build_script_failure_is_extracted(self) -> None:
        text = (
            "   Compiling foo v0.1.0\n"
            "warning: unused variable\n\n"
            "error: failed to run custom build command for `foo v0.1.0`\n\n"
            "--- stderr\n"
            "thread 'main' panicked at build.rs:3:5:\n"
            "boom\n"
            "note: run with `RUST_BACKTRACE=1` environment variable to display a backtrace\n"
        )
        extracted = cargoy._stderr_root_errors(text)
        self.assertEqual(extracted[0], "error: failed to run custom build command for `foo v0.1.0`")
        self.assertIn("boom", extracted)
        self.assertIn("thread 'main' panicked at build.rs:3:5:", extracted)

    def test_summary_errors_are_ignored(self) -> None:
        text = "error: could not compile `x` (bin \"x\") due to 2 previous errors\n"
        self.assertEqual(cargoy._stderr_root_errors(text), [])


class StaleScanTests(unittest.TestCase):
    def test_stale_tree_is_fully_walked_for_exact_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target"
            nested = target / "debug" / "deps"
            nested.mkdir(parents=True)
            payload = nested / "a.bin"
            payload.write_bytes(b"x" * 10)
            old = time.time() - 5 * 86400
            for entry in (payload, nested, nested.parent, target):
                os.utime(entry, (old, old))
            stale, size, latest = cargoy.dir_stale_scan(target, time.time() - 3 * 86400)
            self.assertTrue(stale)
            self.assertEqual(size, 10)
            self.assertLess(latest, time.time() - 4 * 86400)

    def test_active_tree_short_circuits_and_skips_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target"
            nested = target / "debug"
            nested.mkdir(parents=True)
            old_file = nested / "old.bin"
            old_file.write_bytes(b"x" * 10)
            fresh_file = nested / "fresh.bin"
            fresh_file.write_bytes(b"y" * 1)
            old = time.time() - 5 * 86400
            for entry in (old_file, nested, target):
                os.utime(entry, (old, old))
            stale, size, latest = cargoy.dir_stale_scan(target, time.time() - 3 * 86400)
            self.assertFalse(stale)
            self.assertEqual(size, 0)
            self.assertGreater(latest, time.time() - 60)


class SetupTests(unittest.TestCase):
    def _run(self, root: Path, *, files: list[str] | None = None, dry_run: bool = False) -> tuple[int, str]:
        args = argparse.Namespace(dir=str(root), files=files, dry_run=dry_run)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cargoy.cmd_setup(args)
        return rc, out.getvalue()

    def test_creates_agents_md_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rc, out = self._run(root)
            self.assertEqual(rc, 0)
            guide = root / "AGENTS.md"
            self.assertTrue(guide.exists())
            self.assertIn("create", out)
            text = guide.read_text(encoding="utf-8")
            self.assertIn(cargoy.SETUP_START, text)
            self.assertIn(cargoy.SETUP_END, text)
            self.assertIn("cargoy check", text)
            rc, out = self._run(root)
            self.assertEqual(rc, 0)
            self.assertIn("unchanged", out)
            self.assertEqual(guide.read_text(encoding="utf-8"), text)

    def test_appends_to_existing_file_and_updates_managed_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guide = root / "CLAUDE.md"
            guide.write_text("# My rules\n\nkeep me\n", encoding="utf-8")
            rc, out = self._run(root)
            self.assertEqual(rc, 0)
            self.assertIn("append", out)
            text = guide.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("# My rules\n\nkeep me\n"))
            self.assertIn(cargoy.SETUP_START, text)

            # Replace the managed block with stale content and trailing user text.
            guide.write_text(
                "intro\n\n" + cargoy.SETUP_START + "\nold block\n" + cargoy.SETUP_END + "\n\nfooter\n",
                encoding="utf-8",
            )
            rc, out = self._run(root)
            self.assertEqual(rc, 0)
            self.assertIn("update", out)
            updated = guide.read_text(encoding="utf-8")
            self.assertNotIn("old block", updated)
            self.assertIn("## Rust build workflow (cargoy)", updated)
            self.assertTrue(updated.startswith("intro\n\n"))
            self.assertTrue(updated.rstrip().endswith("footer"))

    def test_dry_run_does_not_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rc, out = self._run(root, dry_run=True)
            self.assertEqual(rc, 0)
            self.assertIn("would create", out)
            self.assertFalse((root / "AGENTS.md").exists())

    def test_explicit_relative_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rc, _ = self._run(root, files=["docs/AGENT.md"])
            self.assertEqual(rc, 0)
            self.assertTrue((root / "docs" / "AGENT.md").exists())


class WorkspaceAndSymlinkTests(unittest.TestCase):
    @staticmethod
    def _backdate(path: Path, days: float = 5.0) -> None:
        old = time.time() - days * 86400
        for root, dirs, files in os.walk(path, topdown=False):
            for name in dirs + files:
                os.utime(os.path.join(root, name), (old, old))
        os.utime(path, (old, old))

    def test_discover_subdirectory_workspace_and_incremental(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            tauri = root / "src-tauri"
            tauri.mkdir()
            manifest = tauri / "Cargo.toml"
            manifest.write_text(
                '[package]\nname = "app"\nversion = "0.1.0"\n\n[profile.dev]\nincremental = false\n',
                encoding="utf-8",
            )
            self.assertEqual(cargoy._discover_cargo_root(root, root), tauri)
            self.assertEqual(cargoy._discover_cargo_root(tauri, root), tauri)
            env = {"CARGO_HOME": str(root / "cargo_home")}
            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("CARGO_INCREMENTAL", None)
                inc, inc_src = cargoy._effective_incremental([], tauri)
            self.assertEqual(inc, "0")
            self.assertEqual(Path(inc_src.split(" [")[0]).resolve(), manifest.resolve())

    def test_broken_target_symlink_detected_in_doctor_and_gc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "Cargo.toml").write_text('[package]\nname = "t"\nversion = "0.1.0"\n', encoding="utf-8")
            missing = root / "unmounted-ssd" / "t"
            link = root / "target"
            try:
                link.symlink_to(missing)
            except OSError as exc:
                self.skipTest(f"symlinks unavailable: {exc}")

            info = cargoy._inspect_target_path(link)
            self.assertTrue(info["present"])
            self.assertTrue(info["is_symlink"])
            self.assertTrue(info["broken"])

            worktrees = [{"path": str(root), "branch": "refs/heads/main"}]
            env = {"CARGO_HOME": str(root / "cargo_home"), "CARGOY_CONFIG": ""}
            doc_out = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch("cargoy.get_git_worktrees", return_value=worktrees),
                contextlib.redirect_stdout(doc_out),
            ):
                os.environ.pop("RUSTC_WRAPPER", None)
                os.environ.pop("CARGO_INCREMENTAL", None)
                os.environ.pop("CARGOY_FOLLOW_SYMLINKS_UNDER", None)
                rc = cargoy.cmd_doctor(argparse.Namespace(dir=str(root), sizes=False))
            self.assertEqual(rc, 1)
            self.assertIn("BROKEN TARGET SYMLINK", doc_out.getvalue())

            gc_out = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"CARGOY_CONFIG": ""}, clear=False),
                mock.patch("cargoy.get_git_worktrees", return_value=worktrees),
                contextlib.redirect_stdout(gc_out),
            ):
                os.environ.pop("CARGOY_FOLLOW_SYMLINKS_UNDER", None)
                rc_gc = cargoy.cmd_gc(
                    argparse.Namespace(dir=str(root), stale_days=3.0, apply=False, prune=False, follow_symlinks_under=None)
                )
            self.assertEqual(rc_gc, 0)
            self.assertIn("[BROKEN]", gc_out.getvalue())
            self.assertTrue(link.is_symlink())

    def test_gc_follow_symlinks_under_allowlist_and_shared_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ext_allowed = root / "ext-allowed"
            ext_other = root / "ext-other"
            ext_allowed.mkdir()
            ext_other.mkdir()

            main_wt = root / "main"
            stale_wt = root / "stale"
            outside_wt = root / "outside"
            shared_wt = root / "shared"
            for d in (main_wt, stale_wt, outside_wt, shared_wt):
                d.mkdir()

            main_real = ext_allowed / "main-target"
            stale_real = ext_allowed / "stale-target"
            outside_real = ext_other / "outside-target"
            for d, payload in ((main_real, b"m" * 4), (stale_real, b"s" * 7), (outside_real, b"o" * 5)):
                (d / "debug").mkdir(parents=True)
                (d / "debug" / "a.bin").write_bytes(payload)
                self._backdate(d)

            try:
                (main_wt / "target").symlink_to(main_real)
                (stale_wt / "target").symlink_to(stale_real)
                (outside_wt / "target").symlink_to(outside_real)
                (shared_wt / "target").symlink_to(main_real)
            except OSError as exc:
                self.skipTest(f"symlinks unavailable: {exc}")

            worktrees = [
                {"path": str(main_wt), "branch": "refs/heads/main"},
                {"path": str(stale_wt), "branch": "refs/heads/stale"},
                {"path": str(outside_wt), "branch": "refs/heads/outside"},
                {"path": str(shared_wt), "branch": "refs/heads/shared"},
            ]

            gc_out = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"CARGOY_CONFIG": ""}, clear=False),
                mock.patch("cargoy.get_git_worktrees", return_value=worktrees),
                contextlib.redirect_stdout(gc_out),
            ):
                os.environ.pop("CARGOY_FOLLOW_SYMLINKS_UNDER", None)
                rc = cargoy.cmd_gc(
                    argparse.Namespace(
                        dir=str(main_wt),
                        stale_days=3.0,
                        apply=True,
                        prune=False,
                        follow_symlinks_under=[str(ext_allowed)],
                    )
                )
            text = gc_out.getvalue()
            self.assertEqual(rc, 0, text)
            self.assertIn("[SYMLINK]", text)
            self.assertIn("[SHARED]", text)
            self.assertIn("[STALE ]", text)
            self.assertFalse(stale_real.exists())
            self.assertFalse((stale_wt / "target").is_symlink())
            self.assertTrue(main_real.exists())
            self.assertTrue(outside_real.exists())


class SccacheAndStreamingTests(unittest.TestCase):
    def test_probe_sccache_stats_parses_multilevel_and_timeout(self) -> None:
        sample = json.dumps(
            {
                "cache_location": "Multi-level (2 levels)",
                "stats": {
                    "cache_hits": {"counts": {"Rust": 8}},
                    "cache_misses": {"counts": {"Rust": 2}},
                    "cache_timeouts": 1,
                    "cache_read_errors": 0,
                    "cache_write_errors": 0,
                    "cache_errors": {"counts": {}},
                    "multi_level": [
                        {"name": "L0 (disk)", "hits": 5, "misses": 5, "write_failures": 0},
                        {"name": "L1 (s3)", "hits": 3, "misses": 2, "write_failures": 2},
                    ],
                },
            }
        )
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout=sample, stderr="")
        with mock.patch("cargoy.subprocess.run", return_value=completed):
            res = cargoy._probe_sccache_stats("/opt/homebrew/bin/sccache")
        self.assertTrue(res["ok"])
        self.assertEqual(res["hits"], 8)
        self.assertEqual(res["misses"], 2)
        self.assertEqual(res["timeouts"], 1)
        self.assertEqual(res["levels"][1]["write_failures"], 2)

        with mock.patch(
            "cargoy.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["sccache"], timeout=2.0),
        ):
            res_to = cargoy._probe_sccache_stats("/opt/homebrew/bin/sccache")
        self.assertFalse(res_to["ok"])
        self.assertTrue(res_to["timeout"])

    def test_streaming_timeout_preserves_partial_diagnostics(self) -> None:
        diag = compiler_message(code="E0308", message="mismatched types")
        script = (
            "import sys, time\n"
            f"sys.stdout.write({diag!r} + '\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(5)\n"
        )
        res = cargoy._run_cargo_streaming([sys.executable, "-c", script], timeout=0.4)
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["rc"], 124)
        compressed = cargoy.compress_cargo_json_stream([line.rstrip("\r\n") for line in res["stdout_lines"]])
        self.assertEqual(len(compressed["errors"]), 1)
        self.assertEqual(compressed["errors"][0].code, "E0308")

    def test_summarize_nextest_output_and_missing_binary(self) -> None:
        stderr = (
            "   Compiling demo v0.1.0\n"
            "    Finished `test` profile\n"
            "        FAIL [   0.012s] (1/1) demo boom\n"
            "     Summary [   0.014s] 1 test run: 0 passed, 1 failed, 0 skipped\n"
            "error: test run failed\n"
        )
        summary = cargoy._summarize_nextest_output(stderr)
        self.assertFalse(any(line.strip().startswith("Compiling ") for line in summary))
        self.assertTrue(any("FAIL [" in line for line in summary))
        self.assertTrue(any("Summary [" in line for line in summary))

        args = argparse.Namespace(
            stdin=False,
            cargo_args=[],
            had_ddash=False,
            max_errors=10,
            include_warnings=False,
            no_cascade_fold=False,
            no_stats=True,
            format="ai",
            timeout=None,
        )
        err = io.StringIO()
        with (
            mock.patch("cargoy.shutil.which", side_effect=lambda name: "/usr/bin/cargo" if name == "cargo" else None),
            contextlib.redirect_stderr(err),
        ):
            rc = cargoy.cmd_cargo_wrap("nextest", args)
        self.assertEqual(rc, 127)
        self.assertIn("cargo-nextest", err.getvalue())

    def test_generate_config_toml_includes_dep_profile_hint(self) -> None:
        content = cargoy.generate_config_toml("multi-worktree", "macos")
        self.assertIn('[profile.dev.package."*"]', content)


class HardlinkAndGcV05Tests(unittest.TestCase):
    @staticmethod
    def _backdate(path: Path, days: float = 5.0) -> None:
        old = time.time() - days * 86400
        for root, dirs, files in os.walk(path, topdown=False):
            for name in dirs + files:
                os.utime(os.path.join(root, name), (old, old))
        os.utime(path, (old, old))

    def test_dir_stats_and_stale_scan_deduplicate_hardlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target"
            (target / "a").mkdir(parents=True)
            (target / "b").mkdir(parents=True)
            src = target / "a" / "shared.o"
            src.write_bytes(b"x" * 100)
            dst = target / "b" / "shared.o"
            try:
                os.link(src, dst)
            except OSError as exc:
                self.skipTest(f"hardlinks unavailable: {exc}")
            unique = target / "a" / "unique.o"
            unique.write_bytes(b"y" * 25)

            size, _ = cargoy.dir_stats(target)
            self.assertEqual(size, 125)

            self._backdate(target, days=5.0)
            is_stale, stale_size, _ = cargoy.dir_stale_scan(target, time.time() - 3 * 86400)
            self.assertTrue(is_stale)
            self.assertEqual(stale_size, 125)

    def test_gc_skips_main_scan_unless_sizes_and_protects_dirty_merged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            main_wt = root / "main"
            clean_wt = root / "clean"
            dirty_wt = root / "dirty"
            for d in (main_wt, clean_wt, dirty_wt):
                (d / "target").mkdir(parents=True)
            worktrees = [
                {"path": str(main_wt), "branch": "refs/heads/main"},
                {"path": str(clean_wt), "branch": "refs/heads/feat-clean"},
                {"path": str(dirty_wt), "branch": "refs/heads/feat-dirty"},
            ]
            with (
                mock.patch.dict(os.environ, {"CARGOY_CONFIG": ""}, clear=False),
                mock.patch("cargoy.get_git_worktrees", return_value=worktrees),
                mock.patch("cargoy._is_worktree_merged", return_value=True),
                mock.patch(
                    "cargoy._is_worktree_dirty",
                    side_effect=lambda p: p.resolve() == dirty_wt.resolve(),
                ),
                mock.patch("cargoy.dir_stats", return_value=(1024, time.time())) as m_stats,
                mock.patch("cargoy.dir_stale_scan", return_value=(False, 0, time.time())),
            ):
                os.environ.pop("CARGOY_FOLLOW_SYMLINKS_UNDER", None)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = cargoy.cmd_gc(
                        argparse.Namespace(
                            dir=str(main_wt),
                            stale_days=3.0,
                            apply=False,
                            merged=True,
                            sizes=False,
                            sweep_build_hashes=False,
                            prune=False,
                            follow_symlinks_under=None,
                        )
                    )
                self.assertEqual(rc, 0)
                text = out.getvalue()
                self.assertIn("[MAIN  ] main", text)
                self.assertIn("kept", text)
                self.assertIn("[MERGED] feat-clean", text)
                self.assertIn("[DIRTY ] feat-dirty", text)
                # dir_stats called only for clean_wt, NOT for main_wt when sizes=False
                self.assertEqual(m_stats.call_count, 1)
                self.assertEqual(m_stats.call_args[0][0].resolve(), (clean_wt / "target").resolve())

                m_stats.reset_mock()
                out2 = io.StringIO()
                with contextlib.redirect_stdout(out2):
                    cargoy.cmd_gc(
                        argparse.Namespace(
                            dir=str(main_wt),
                            stale_days=3.0,
                            apply=False,
                            merged=False,
                            sizes=True,
                            sweep_build_hashes=False,
                            prune=False,
                            follow_symlinks_under=None,
                        )
                    )
                self.assertEqual(m_stats.call_count, 1)
                self.assertEqual(m_stats.call_args[0][0].resolve(), (main_wt / "target").resolve())

    def test_scan_stale_build_hashes_keeps_newest_and_ignores_legacy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            build = target / "debug" / "build"
            # Crate A: two stale hashes -> keep the newer of the two
            a_old = build / "crate_a" / "0000000000000001"
            a_new = build / "crate_a" / "0000000000000002"
            (a_old / "out").mkdir(parents=True)
            (a_old / "out" / "bin").write_bytes(b"a" * 50)
            (a_new / "fingerprint").mkdir(parents=True)
            (a_new / "fingerprint" / "fp").write_bytes(b"b" * 10)
            self._backdate(a_old, days=10.0)
            self._backdate(a_new, days=5.0)
            # Legacy Cargo <1.100 dir should be ignored completely
            legacy = build / "anyhow-1a34f008b1c7f4b2"
            (legacy / "out").mkdir(parents=True)
            (legacy / "out" / "lib").write_bytes(b"l" * 20)
            self._backdate(legacy, days=10.0)
            # Single-hash crate should never be returned
            single = build / "crate_b" / "abcdef0123456789"
            (single / "out").mkdir(parents=True)
            (single / "out" / "x").write_bytes(b"c" * 30)
            self._backdate(single, days=10.0)

            res = cargoy._scan_stale_build_hashes(target, time.time() - 3 * 86400)
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0][1], "crate_a")
            self.assertEqual(res[0][2], a_old)
            self.assertEqual(res[0][3], 50)


class WrapSubdirAndNextestV05Tests(unittest.TestCase):
    def _base_args(self, root: Path, cargo_args: list[str] | None = None) -> argparse.Namespace:
        return argparse.Namespace(
            dir=str(root),
            stdin=False,
            cargo_args=cargo_args or [],
            had_ddash=False,
            max_errors=10,
            include_warnings=False,
            no_cascade_fold=False,
            no_stats=True,
            format="ai",
            timeout=None,
        )

    def test_cmd_cargo_wrap_discovers_subdir_workspace_and_respects_manifest_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sub = root / "src-tauri"
            sub.mkdir()
            (sub / "Cargo.toml").write_text('[package]\nname = "app"\nversion = "0.1.0"\n', encoding="utf-8")

            seen_cwd: list[Path | None] = []

            def fake_stream(cmd: list[str], timeout: float | None = None, cwd: Path | None = None) -> dict[str, object]:
                seen_cwd.append(cwd)
                return {"rc": 0, "stdout_lines": [], "stderr_text": "", "timed_out": False, "interrupted": False}

            with (
                mock.patch("cargoy.shutil.which", return_value="/usr/bin/cargo"),
                mock.patch("cargoy.get_git_worktrees", return_value=[]),
                mock.patch("cargoy._run_cargo_streaming", side_effect=fake_stream),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                cargoy.cmd_cargo_wrap("check", self._base_args(root))
                self.assertEqual(seen_cwd[-1], sub)

                cargoy.cmd_cargo_wrap("check", self._base_args(root, ["--manifest-path", "custom/Cargo.toml"]))
                self.assertEqual(seen_cwd[-1], root)

    def test_nextest_injects_status_level_fail_and_respects_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            seen_cmds: list[list[str]] = []

            def fake_stream(cmd: list[str], timeout: float | None = None, cwd: Path | None = None) -> dict[str, object]:
                seen_cmds.append(cmd)
                return {"rc": 0, "stdout_lines": [], "stderr_text": "", "timed_out": False, "interrupted": False}

            with (
                mock.patch("cargoy.shutil.which", return_value="/usr/bin/tool"),
                mock.patch("cargoy.get_git_worktrees", return_value=[]),
                mock.patch("cargoy._run_cargo_streaming", side_effect=fake_stream),
                mock.patch.dict(os.environ, {}, clear=False),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                os.environ.pop("NEXTEST_STATUS_LEVEL", None)
                cargoy.cmd_cargo_wrap("nextest", self._base_args(root))
                self.assertIn("--status-level=fail", seen_cmds[-1])

                cargoy.cmd_cargo_wrap("nextest", self._base_args(root, ["--status-level=all"]))
                self.assertNotIn("--status-level=fail", seen_cmds[-1])

    def test_nextest_preserves_multi_failures_drops_pass_and_keeps_timeout_summary(self) -> None:
        pass_lines = "\n".join(f"        PASS [   0.001s] ({i}/50) pkg ok_{i}" for i in range(1, 51))
        fail_block = (
            f"{pass_lines}\n"
            "        FAIL [   0.012s] (51/52) pkg first_fail\n"
            "--- STDERR:              pkg first_fail ---\n"
            "noise line 1\n"
            "thread 'first_fail' panicked at src/lib.rs:10:5:\n"
            "expected foo\n"
            "        FAIL [   0.015s] (52/52) pkg second_fail\n"
            "--- STDERR:              pkg second_fail ---\n"
            "thread 'second_fail' panicked at src/lib.rs:20:5:\n"
            "assertion `left == right` failed\n"
            "────────────\n"
            "     Summary [   1.000s] 52 tests run: 50 passed, 2 failed, 0 skipped\n"
            "        FAIL [   0.012s] pkg first_fail\n"
            "        FAIL [   0.015s] pkg second_fail\n"
            "error: test run failed\n"
        )
        summary = cargoy._summarize_nextest_output(fail_block)
        joined = "\n".join(summary)
        self.assertNotIn("PASS [", joined)
        self.assertIn("first_fail", joined)
        self.assertIn("second_fail", joined)
        self.assertIn("expected foo", joined)
        self.assertIn("Summary [", joined)
        self.assertEqual(sum(1 for ln in summary if "FAIL [" in ln and "first_fail" in ln), 1)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake_res = {
                "rc": 124,
                "stdout_lines": [],
                "stderr_text": "        PASS [ 0.01s] pkg ok\n        FAIL [ 0.02s] pkg boom\n",
                "timed_out": True,
                "interrupted": False,
            }
            out = io.StringIO()
            with (
                mock.patch("cargoy.shutil.which", return_value="/usr/bin/tool"),
                mock.patch("cargoy.get_git_worktrees", return_value=[]),
                mock.patch("cargoy._run_cargo_streaming", return_value=fake_res),
                contextlib.redirect_stdout(out),
            ):
                rc = cargoy.cmd_cargo_wrap("nextest", self._base_args(root))
            self.assertEqual(rc, 124)
            text = out.getvalue()
            self.assertIn("[nextest output]", text)
            self.assertIn("FAIL [ 0.02s] pkg boom", text)
            self.assertNotIn("PASS [", text)


class DoctorV05AdvisoriesTests(unittest.TestCase):
    def test_doctor_advises_on_endpoint_capacity_shim_profile_and_guide_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / ".cargo").mkdir()
            (root / ".cargo" / "config.toml").write_text('[build]\nrustc-wrapper = "sccache"\n', encoding="utf-8")
            (root / "Cargo.toml").write_text('[package]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
            inc = root / "target" / "debug" / "incremental"
            inc.mkdir(parents=True)
            (inc / "stamp").write_bytes(b"1")
            (root / "AGENTS.md").write_text(
                f"{cargoy.SETUP_START}\nold text\n{cargoy.SETUP_END}\n",
                encoding="utf-8",
            )

            probe = {
                "ok": True,
                "location": 'Multi-level (2 levels)',
                "cache_size": 28 * 1024**3,
                "max_cache_size": 30 * 1024**3,
                "hits": 10,
                "misses": 2,
                "timeouts": 0,
                "read_errors": 0,
                "write_errors": 0,
                "cache_errors": 0,
                "levels": [{"name": "L0 (disk)", "location": 'Local disk: "/tmp/sc"', "hits": 10, "misses": 2, "write_failures": 0}],
            }
            env = {
                "CARGO_HOME": str(root / "cargo_home"),
                "CARGO_INCREMENTAL": "0",
                "SCCACHE_ENDPOINT": "http://127.0.0.1:9999",
                "CARGOY_CONFIG": "",
            }
            out = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch("cargoy.get_git_worktrees", return_value=[]),
                mock.patch(
                    "cargoy.shutil.which",
                    side_effect=lambda name: "/home/u/.local/share/mise/shims/" + name
                    if name in ("rustc", "cargo")
                    else "/opt/homebrew/bin/sccache",
                ),
                mock.patch("cargoy.run_cmd_capture", return_value=(0, "rustc 1.100.1", "")),
                mock.patch("cargoy._probe_sccache_stats", return_value=probe),
                mock.patch("cargoy._probe_endpoint_tcp", return_value=(False, "127.0.0.1:9999 unreachable (refused)")),
                contextlib.redirect_stdout(out),
            ):
                os.environ.pop("RUSTC_WRAPPER", None)
                os.environ.pop("RUSTC_WORKSPACE_WRAPPER", None)
                rc = cargoy.cmd_doctor(argparse.Namespace(dir=str(root), sizes=False))

            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("L0=28.0GB/30.0GB", text)
            self.assertIn("local disk cache is at", text)
            self.assertIn("sccache remote endpoint `http://127.0.0.1:9999` is unreachable", text)
            self.assertIn("version-manager shim", text)
            self.assertIn("target/debug/incremental/", text)
            self.assertIn("Cargo.toml lacks `[profile.dev]`", text)
            self.assertIn("outdated cargoy managed block in AGENTS.md", text)


class V06ConfigJsonAndSweepTests(unittest.TestCase):
    @staticmethod
    def _backdate(path: Path, days: float = 5.0) -> None:
        old = time.time() - days * 86400
        for root, dirs, files in os.walk(path, topdown=False):
            for name in dirs + files:
                os.utime(os.path.join(root, name), (old, old))
        os.utime(path, (old, old))

    def test_user_config_env_and_cli_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cfg_dir = root / "from_cfg"
            env_dir = root / "from_env"
            cli_dir = root / "from_cli"
            for d in (cfg_dir, env_dir, cli_dir):
                d.mkdir()
            cfg_file = root / "config.toml"
            cfg_file.write_text(
                f"[gc]\nfollow_symlinks_under = [{json.dumps(str(cfg_dir))}]\nstale_days = 7.5\n\n"
                '[doctor]\nignore_advisories = ["Shim", "dev-profile"]\n',
                encoding="utf-8",
            )
            env = {
                "CARGOY_CONFIG": str(cfg_file),
                "CARGOY_FOLLOW_SYMLINKS_UNDER": str(env_dir),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                user_cfg = cargoy._load_user_config()
                roots = cargoy._merge_allowed_symlink_roots([str(cli_dir)], user_cfg)
            self.assertEqual(user_cfg["stale_days"], 7.5)
            self.assertEqual(user_cfg["ignore_advisories"], {"shim", "dev-profile"})
            self.assertEqual(roots, [cli_dir, env_dir, cfg_dir])

            with mock.patch.dict(os.environ, {"CARGOY_CONFIG": ""}, clear=False):
                empty = cargoy._load_user_config()
            self.assertEqual(empty["follow_symlinks_under"], [])
            self.assertIsNone(empty["stale_days"])
            self.assertEqual(empty["ignore_advisories"], set())

    def test_doctor_default_l0_size_partial_profile_nextest_shim_ignore_and_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / ".cargo").mkdir()
            (root / ".cargo" / "config.toml").write_text('[build]\nrustc-wrapper = "sccache"\n', encoding="utf-8")
            (root / "Cargo.toml").write_text(
                '[package]\nname = "demo"\nversion = "0.1.0"\n\n'
                '[profile.dev]\ndebug = "line-tables-only"\n\n'
                '[profile.dev.package."*"]\nopt-level = 2\n',
                encoding="utf-8",
            )
            (root / "target").mkdir()
            l0 = root / "l0_cache"
            l0.mkdir()
            (l0 / "obj").write_bytes(b"a" * 1024)
            probe = {
                "ok": True,
                "location": "Multi-level (2 levels)",
                "cache_size": None,
                "max_cache_size": 10 * 1024,
                "hits": 2,
                "misses": 2,
                "timeouts": 0,
                "read_errors": 0,
                "write_errors": 0,
                "cache_errors": 0,
                "levels": [{"name": "L0 (disk)", "location": f'Local disk: "{l0}"', "hits": 2, "misses": 2, "write_failures": 0}],
            }
            env = {"CARGO_HOME": str(root / "cargo_home"), "CARGO_INCREMENTAL": "0", "CARGOY_CONFIG": ""}

            def fake_which(name: str) -> str | None:
                if name == "cargo-nextest":
                    return "/home/u/.local/share/mise/shims/cargo-nextest"
                if name in ("rustc", "cargo"):
                    return f"/usr/bin/{name}"
                if name == "sccache":
                    return "/opt/homebrew/bin/sccache"
                return None

            out = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch("cargoy.get_git_worktrees", return_value=[]),
                mock.patch("cargoy.shutil.which", side_effect=fake_which),
                mock.patch("cargoy.run_cmd_capture", return_value=(0, "rustc 1.100.1", "")),
                mock.patch("cargoy._probe_sccache_stats", return_value=probe),
                contextlib.redirect_stdout(out),
            ):
                os.environ.pop("RUSTC_WRAPPER", None)
                os.environ.pop("RUSTC_WORKSPACE_WRAPPER", None)
                os.environ.pop("SCCACHE_ENDPOINT", None)
                rc = cargoy.cmd_doctor(argparse.Namespace(dir=str(root), sizes=False, format="json"))

            self.assertEqual(rc, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["schema"], "cargoy.doctor/1")
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["sccache"]["cache_size_bytes"], 1024)
            codes = {item["code"] for item in payload["advisories"]}
            self.assertIn("shim", codes)
            self.assertIn("dev-profile", codes)
            shim_msg = next(item["message"] for item in payload["advisories"] if item["code"] == "shim")
            self.assertIn("cargo-nextest", shim_msg)

            # With debug = false and ignore_advisories = ["shim"], both advisories clear.
            (root / "Cargo.toml").write_text(
                '[package]\nname = "demo"\nversion = "0.1.0"\n\n'
                '[profile.dev]\ndebug = "line-tables-only"\n\n'
                '[profile.dev.package."*"]\nopt-level = 2\ndebug = false\n',
                encoding="utf-8",
            )
            cfg = root / "cargoy.toml"
            cfg.write_text('[doctor]\nignore_advisories = ["shim"]\n', encoding="utf-8")
            out2 = io.StringIO()
            with (
                mock.patch.dict(os.environ, {**env, "CARGOY_CONFIG": str(cfg)}, clear=False),
                mock.patch("cargoy.get_git_worktrees", return_value=[]),
                mock.patch("cargoy.shutil.which", side_effect=fake_which),
                mock.patch("cargoy.run_cmd_capture", return_value=(0, "rustc 1.100.1", "")),
                mock.patch("cargoy._probe_sccache_stats", return_value=probe),
                contextlib.redirect_stdout(out2),
            ):
                os.environ.pop("RUSTC_WRAPPER", None)
                os.environ.pop("RUSTC_WORKSPACE_WRAPPER", None)
                os.environ.pop("SCCACHE_ENDPOINT", None)
                cargoy.cmd_doctor(argparse.Namespace(dir=str(root), sizes=False, format="json"))
            payload2 = json.loads(out2.getvalue())
            self.assertEqual(payload2["advisories"], [])

    def test_gc_sweep_incremental_multi_wt_hashes_and_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            main_wt = root / "main"
            sec_wt = root / "sec"
            (main_wt / ".cargo").mkdir(parents=True)
            (main_wt / ".cargo" / "config.toml").write_text(
                '[build]\nrustc-wrapper = "sccache"\n\n[profile.dev]\nincremental = false\n',
                encoding="utf-8",
            )
            # Create build hashes in BOTH main and active secondary worktree
            for wt_dir in (main_wt, sec_wt):
                old_h = wt_dir / "target" / "debug" / "build" / "crate_x" / "0000000000000001"
                new_h = wt_dir / "target" / "debug" / "build" / "crate_x" / "0000000000000002"
                (old_h / "out").mkdir(parents=True)
                (old_h / "out" / "o").write_bytes(b"o" * 40)
                (new_h / "out").mkdir(parents=True)
                (new_h / "out" / "n").write_bytes(b"n" * 10)
                self._backdate(old_h, days=6.0)
                inc = wt_dir / "target" / "debug" / "incremental"
                inc.mkdir(parents=True)
                (inc / "stale.bin").write_bytes(b"i" * 20)

            worktrees = [
                {"path": str(main_wt), "branch": "refs/heads/main"},
                {"path": str(sec_wt), "branch": "refs/heads/active"},
            ]
            env = {"CARGO_HOME": str(root / "cargo_home"), "CARGOY_CONFIG": ""}
            real_chain = cargoy.cargo_config_chain

            def _scoped_chain(p: Path) -> list[cargoy.CargoConfigSource]:
                return [s for s in real_chain(p) if s.path.resolve().is_relative_to(root)]

            # Dry-run JSON: sweeps both retained targets for hashes + incremental dirs
            out = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch("cargoy.get_git_worktrees", return_value=worktrees),
                mock.patch("cargoy.cargo_config_chain", side_effect=_scoped_chain),
                contextlib.redirect_stdout(out),
            ):
                os.environ.pop("RUSTC_WRAPPER", None)
                os.environ.pop("CARGO_INCREMENTAL", None)
                os.environ.pop("CARGOY_FOLLOW_SYMLINKS_UNDER", None)
                rc = cargoy.cmd_gc(
                    argparse.Namespace(
                        dir=str(main_wt),
                        stale_days=3.0,
                        apply=False,
                        merged=False,
                        sizes=False,
                        sweep_build_hashes=True,
                        sweep_incremental=True,
                        format="json",
                        prune=False,
                        follow_symlinks_under=None,
                    )
                )
            self.assertEqual(rc, 0)
            data = json.loads(out.getvalue())
            self.assertEqual(data["schema"], "cargoy.gc/1")
            self.assertTrue(data["ok"])
            self.assertEqual(len(data["build_hashes"]), 2)
            self.assertEqual(len(data["incremental_dirs"]), 2)
            self.assertEqual(data["reclaimable_bytes"], 120)

            # Skip incremental sweep when CARGO_INCREMENTAL=1
            out_skip = io.StringIO()
            with (
                mock.patch.dict(os.environ, {**env, "CARGO_INCREMENTAL": "1"}, clear=False),
                mock.patch("cargoy.get_git_worktrees", return_value=worktrees),
                mock.patch("cargoy.cargo_config_chain", side_effect=_scoped_chain),
                contextlib.redirect_stdout(out_skip),
            ):
                os.environ.pop("RUSTC_WRAPPER", None)
                os.environ.pop("CARGOY_FOLLOW_SYMLINKS_UNDER", None)
                cargoy.cmd_gc(
                    argparse.Namespace(
                        dir=str(main_wt),
                        stale_days=3.0,
                        apply=False,
                        merged=False,
                        sizes=False,
                        sweep_build_hashes=False,
                        sweep_incremental=True,
                        format="json",
                        prune=False,
                        follow_symlinks_under=None,
                    )
                )
            skip_data = json.loads(out_skip.getvalue())
            self.assertEqual(skip_data["incremental_dirs"], [])
            self.assertIn("incremental is enabled", skip_data["incremental_skipped_reason"])

            # Apply deletes old hashes and incremental dirs across both worktrees, keeps newest hashes
            out_apply = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch("cargoy.get_git_worktrees", return_value=worktrees),
                mock.patch("cargoy.cargo_config_chain", side_effect=_scoped_chain),
                contextlib.redirect_stdout(out_apply),
            ):
                os.environ.pop("RUSTC_WRAPPER", None)
                os.environ.pop("CARGO_INCREMENTAL", None)
                os.environ.pop("CARGOY_FOLLOW_SYMLINKS_UNDER", None)
                rc_apply = cargoy.cmd_gc(
                    argparse.Namespace(
                        dir=str(main_wt),
                        stale_days=3.0,
                        apply=True,
                        merged=False,
                        sizes=False,
                        sweep_build_hashes=True,
                        sweep_incremental=True,
                        format="json",
                        prune=False,
                        follow_symlinks_under=None,
                    )
                )
            self.assertEqual(rc_apply, 0)
            apply_data = json.loads(out_apply.getvalue())
            self.assertEqual(apply_data["reclaimed_bytes"], 120)
            for wt_dir in (main_wt, sec_wt):
                self.assertFalse((wt_dir / "target" / "debug" / "build" / "crate_x" / "0000000000000001").exists())
                self.assertTrue((wt_dir / "target" / "debug" / "build" / "crate_x" / "0000000000000002").exists())
                self.assertFalse((wt_dir / "target" / "debug" / "incremental").exists())


class WindowsAndHybridOptimizationsTests(unittest.TestCase):
    @staticmethod
    def _backdate(path: Path, days: float = 5.0) -> None:
        old = time.time() - days * 86400
        for root, dirs, files in os.walk(path, topdown=False):
            for name in dirs + files:
                os.utime(os.path.join(root, name), (old, old))
        os.utime(path, (old, old))

    def test_build_incremental_precedence_and_hybrid_sccache_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / ".cargo").mkdir()
            cfg = root / ".cargo" / "config.toml"
            cfg.write_text(
                '[build]\nincremental = true\nrustc-wrapper = "sccache"\n',
                encoding="utf-8",
            )
            (root / "Cargo.toml").write_text(
                '[package]\nname = "demo"\nversion = "0.1.0"\n\n[profile.dev]\nincremental = false\ndebug = "line-tables-only"\n\n'
                '[profile.dev.package."*"]\nopt-level = 2\ndebug = false\n',
                encoding="utf-8",
            )
            inc = root / "target" / "debug" / "incremental"
            inc.mkdir(parents=True)
            (inc / "active.bin").write_bytes(b"1234")

            env = {"CARGO_HOME": str(root / "cargo_home"), "CARGOY_CONFIG": ""}
            with mock.patch.dict(os.environ, env, clear=False):
                for key in ("RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "CARGO_INCREMENTAL"):
                    os.environ.pop(key, None)
                chain = cargoy.cargo_config_chain(root)
                inc_val, inc_src = cargoy._effective_incremental(chain, root)
            self.assertEqual(inc_val, "1")
            self.assertIn("[build].incremental", inc_src)

            # Doctor treats [build].incremental=true + sccache as hybrid advisory (exit 0),
            # not a hard conflict, and does not flag active incremental dir as stale.
            probe = {
                "ok": True,
                "version": "0.22.0",
                "location": "s3, name: sccache, prefix: /",
                "cache_size": None,
                "max_cache_size": None,
                "hits": 12,
                "misses": 3,
                "non_cacheable_compilations": 4,
                "not_cached": {"incremental": 3, "proc-macro": 1},
                "basedirs": [],
                "timeouts": 0,
                "read_errors": 0,
                "write_errors": 0,
                "cache_errors": 0,
                "levels": [],
            }
            doc_out = io.StringIO()
            with (
                mock.patch.dict(
                    os.environ,
                    {**env, "AWS_ACCESS_KEY_ID": "test-key"},
                    clear=False,
                ),
                mock.patch("cargoy.get_git_worktrees", return_value=[]),
                mock.patch(
                    "cargoy.shutil.which",
                    side_effect=lambda name: f"/usr/bin/{name}" if name in ("rustc", "cargo", "sccache") else None,
                ),
                mock.patch("cargoy.run_cmd_capture", return_value=(0, "rustc 1.100.1", "")),
                mock.patch("cargoy._probe_sccache_stats", return_value=probe),
                contextlib.redirect_stdout(doc_out),
            ):
                for key in ("RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "CARGO_INCREMENTAL", "SCCACHE_ENDPOINT"):
                    os.environ.pop(key, None)
                rc = cargoy.cmd_doctor(argparse.Namespace(dir=str(root), sizes=False, format="json"))
            self.assertEqual(rc, 0)
            payload = json.loads(doc_out.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["conflicts"], [])
            codes = {a["code"] for a in payload["advisories"]}
            self.assertIn("sccache-hybrid-incremental", codes)
            self.assertNotIn("stale-incremental", codes)
            self.assertEqual(payload["sccache"]["version"], "0.22.0")
            self.assertEqual(payload["sccache"]["non_cacheable_compilations"], 4)

            # gc --sweep-incremental must NOT delete active incremental dir under [build] incremental = true
            gc_out = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch("cargoy.get_git_worktrees", return_value=[]),
                contextlib.redirect_stdout(gc_out),
            ):
                for key in ("RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "CARGO_INCREMENTAL"):
                    os.environ.pop(key, None)
                rc_gc = cargoy.cmd_gc(
                    argparse.Namespace(
                        dir=str(root),
                        stale_days=3.0,
                        apply=True,
                        merged=False,
                        sizes=False,
                        sweep_build_hashes=False,
                        sweep_incremental=True,
                        format="json",
                        prune=False,
                        follow_symlinks_under=None,
                    )
                )
            self.assertEqual(rc_gc, 0)
            gc_payload = json.loads(gc_out.getvalue())
            self.assertEqual(gc_payload["incremental_dirs"], [])
            self.assertIn("incremental is enabled", gc_payload["incremental_skipped_reason"])
            self.assertTrue(inc.is_dir())

    def test_scoop_shim_mirror_s3_creds_and_rustup_default_audit(self) -> None:
        self.assertEqual(
            cargoy._detect_tool_shim(r"C:\Users\Administrator\scoop\shims\sccache.exe"),
            "scoop",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / ".cargo").mkdir()
            (root / ".cargo" / "config.toml").write_text(
                '[source.crates-io]\nreplace-with = "local-mirror"\n\n'
                '[source.local-mirror]\nregistry = "sparse+http://127.0.0.1:8091/crates-index/"\n\n'
                '[build]\nrustc-wrapper = "sccache"\n',
                encoding="utf-8",
            )
            rustup_home = root / "rustup_home"
            rustup_home.mkdir()
            (rustup_home / "settings.toml").write_text(
                'default_toolchain = "1.97.1-x86_64-pc-windows-msvc"\n',
                encoding="utf-8",
            )
            probe = {
                "ok": True,
                "version": "0.22.0",
                "location": "s3, name: sccache, prefix: /",
                "cache_size": None,
                "max_cache_size": None,
                "hits": 0,
                "misses": 0,
                "non_cacheable_compilations": 0,
                "not_cached": {},
                "basedirs": [],
                "timeouts": 0,
                "read_errors": 0,
                "write_errors": 0,
                "cache_errors": 0,
                "levels": [],
            }
            env = {
                "CARGO_HOME": str(root / "cargo_home"),
                "RUSTUP_HOME": str(rustup_home),
                "CARGO_INCREMENTAL": "0",
                "CARGOY_CONFIG": "",
            }

            def fake_which(name: str) -> str | None:
                if name == "sccache":
                    return "/home/u/scoop/shims/sccache"
                if name in ("rustc", "cargo", "rustup"):
                    return f"/usr/bin/{name}"
                return None

            out = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch("cargoy.get_git_worktrees", return_value=[]),
                mock.patch("cargoy.shutil.which", side_effect=fake_which),
                mock.patch("cargoy.run_cmd_capture", return_value=(0, "rustc 1.100.1", "")),
                mock.patch("cargoy._probe_sccache_stats", return_value=probe),
                mock.patch("cargoy._probe_endpoint_tcp", return_value=(False, "127.0.0.1:8091 unreachable")),
                mock.patch("cargoy.Path.home", return_value=root),
                contextlib.redirect_stdout(out),
            ):
                for k in (
                    "RUSTC_WRAPPER",
                    "RUSTC_WORKSPACE_WRAPPER",
                    "SCCACHE_ENDPOINT",
                    "SCCACHE_BUCKET",
                    "SCCACHE_S3_NO_CREDENTIALS",
                    "AWS_ACCESS_KEY_ID",
                    "AWS_PROFILE",
                    "AWS_WEB_IDENTITY_TOKEN_FILE",
                    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
                    "CARGO_NET_OFFLINE",
                ):
                    os.environ.pop(k, None)
                rc = cargoy.cmd_doctor(argparse.Namespace(dir=str(root), sizes=False, format="json"))
            self.assertEqual(rc, 0)
            data = json.loads(out.getvalue())
            codes = {a["code"] for a in data["advisories"]}
            self.assertIn("crates-mirror", codes)
            self.assertIn("sccache-credentials", codes)
            self.assertIn("shim", codes)
            self.assertIn("rustup-default", codes)
            self.assertEqual(data["mirror"]["name"], "local-mirror")
            self.assertIs(data["mirror"]["reachable"], False)

    def test_windows_linker_strategy_and_override(self) -> None:
        with (
            mock.patch("cargoy.shutil.which", side_effect=lambda n: r"C:\llvm\bin\lld-link.exe" if n in ("lld-link", "rustc") else None),
            mock.patch("cargoy.run_cmd_capture", return_value=(0, "host: x86_64-pc-windows-msvc\n", "")),
            mock.patch("cargoy._find_bundled_rust_lld", return_value=r"C:\rustup\bin\rust-lld.exe"),
        ):
            auto_cfg = cargoy.generate_config_toml("local-fast", "windows")
            active_lines = [ln for ln in auto_cfg.splitlines() if not ln.lstrip().startswith("#")]
            self.assertNotIn('linker = "lld-link"', "\n".join(active_lines))
            self.assertIn('# linker = "lld-link"', auto_cfg)

            opt_in = cargoy.generate_config_toml("local-fast", "windows", preferred_linker="lld-link")
            self.assertIn('linker = "lld-link"', opt_in)

            default_cfg = cargoy.generate_config_toml("local-fast", "windows", preferred_linker="default")
            self.assertNotIn('linker = "lld-link"', default_cfg)

    def test_streaming_utf8_and_process_tree_termination(self) -> None:
        diag = compiler_message(message="类型不匹配: 期望 `String`", label="期望 `String`，找到整数")
        script = (
            "import sys\n"
            "sys.stdout.reconfigure(encoding='utf-8')\n"
            f"sys.stdout.write({diag!r} + '\\n')\n"
            "sys.stdout.flush()\n"
        )
        res = cargoy._run_cargo_streaming([sys.executable, "-c", script], timeout=5.0)
        self.assertEqual(res["rc"], 0)
        compressed = cargoy.compress_cargo_json_stream([ln.rstrip("\r\n") for ln in res["stdout_lines"]])
        self.assertEqual(len(compressed["errors"]), 1)
        self.assertIn("类型不匹配", compressed["errors"][0].message)

    def test_windows_appdata_config_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            appdata = root / "AppData"
            win_cfg = appdata / "cargoy" / "config.toml"
            win_cfg.parent.mkdir(parents=True)
            win_cfg.write_text("[gc]\nstale_days = 9.0\n", encoding="utf-8")
            with (
                mock.patch("cargoy.sys.platform", "win32"),
                mock.patch("cargoy.Path.home", return_value=root / "home"),
                mock.patch.dict(os.environ, {"APPDATA": str(appdata)}, clear=False),
            ):
                os.environ.pop("CARGOY_CONFIG", None)
                os.environ.pop("XDG_CONFIG_HOME", None)
                self.assertEqual(cargoy._user_config_path(), win_cfg)

    def test_gc_deletes_readonly_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            main_wt = root / "main"
            stale_wt = root / "stale"
            (main_wt / "target").mkdir(parents=True)
            ro_file = stale_wt / "target" / "debug" / "readonly.bin"
            ro_file.parent.mkdir(parents=True)
            ro_file.write_bytes(b"r" * 16)
            self._backdate(stale_wt / "target", days=5.0)
            os.chmod(ro_file, 0o444)

            worktrees = [
                {"path": str(main_wt), "branch": "refs/heads/main"},
                {"path": str(stale_wt), "branch": "refs/heads/stale"},
            ]
            out = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"CARGOY_CONFIG": ""}, clear=False),
                mock.patch("cargoy.get_git_worktrees", return_value=worktrees),
                contextlib.redirect_stdout(out),
            ):
                os.environ.pop("CARGOY_FOLLOW_SYMLINKS_UNDER", None)
                rc = cargoy.cmd_gc(
                    argparse.Namespace(
                        dir=str(main_wt),
                        stale_days=3.0,
                        apply=True,
                        merged=False,
                        sizes=False,
                        sweep_build_hashes=False,
                        sweep_incremental=False,
                        format="text",
                        prune=False,
                        follow_symlinks_under=None,
                    )
                )
            self.assertEqual(rc, 0, out.getvalue())
            self.assertFalse((stale_wt / "target").exists())

    @unittest.skipUnless(sys.platform == "win32", "NTFS junctions are Windows-only")
    def test_windows_ntfs_junction_inspect_and_gc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ext = root / "ext"
            ext.mkdir()
            real_target = ext / "wt-target"
            (real_target / "debug").mkdir(parents=True)
            (real_target / "debug" / "a.bin").write_bytes(b"j" * 32)
            self._backdate(real_target, days=5.0)

            main_wt = root / "main"
            wt = root / "wt"
            (main_wt / "target").mkdir(parents=True)
            wt.mkdir()
            junc = wt / "target"
            mk = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junc), str(real_target)],
                capture_output=True,
                text=True,
                check=False,
            )
            if mk.returncode != 0:
                self.skipTest(f"mklink /J unavailable: {mk.stderr or mk.stdout}")

            info = cargoy._inspect_target_path(junc)
            self.assertTrue(info["present"])
            self.assertTrue(info["is_symlink"])
            self.assertTrue(info["is_junction"])
            self.assertFalse(info["broken"])
            self.assertEqual(cargoy.dir_stats(junc), (0, 0.0))

            worktrees = [
                {"path": str(main_wt), "branch": "refs/heads/main"},
                {"path": str(wt), "branch": "refs/heads/feat"},
            ]
            # Without allowlist -> skipped as [SYMLINK]
            out_skip = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"CARGOY_CONFIG": ""}, clear=False),
                mock.patch("cargoy.get_git_worktrees", return_value=worktrees),
                contextlib.redirect_stdout(out_skip),
            ):
                os.environ.pop("CARGOY_FOLLOW_SYMLINKS_UNDER", None)
                cargoy.cmd_gc(
                    argparse.Namespace(
                        dir=str(main_wt),
                        stale_days=3.0,
                        apply=True,
                        merged=False,
                        sizes=False,
                        sweep_build_hashes=False,
                        sweep_incremental=False,
                        format="text",
                        prune=False,
                        follow_symlinks_under=None,
                    )
                )
            self.assertIn("[SYMLINK]", out_skip.getvalue())
            self.assertTrue(real_target.exists())

            # With allowlist -> deletes real_target and unlinks junction cleanly
            out_apply = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"CARGOY_CONFIG": ""}, clear=False),
                mock.patch("cargoy.get_git_worktrees", return_value=worktrees),
                contextlib.redirect_stdout(out_apply),
            ):
                os.environ.pop("CARGOY_FOLLOW_SYMLINKS_UNDER", None)
                rc = cargoy.cmd_gc(
                    argparse.Namespace(
                        dir=str(main_wt),
                        stale_days=3.0,
                        apply=True,
                        merged=False,
                        sizes=False,
                        sweep_build_hashes=False,
                        sweep_incremental=False,
                        format="text",
                        prune=False,
                        follow_symlinks_under=[str(ext)],
                    )
                )
            self.assertEqual(rc, 0, out_apply.getvalue())
            self.assertFalse(real_target.exists())
            self.assertFalse(junc.exists())
            self.assertFalse(cargoy._is_link_or_junction(junc))


class V07MultiRepoUnitHashAndDoctorTests(unittest.TestCase):
    @staticmethod
    def _set_tree_mtime(path: Path, ts: float) -> None:
        for root, dirs, files in os.walk(path, topdown=False):
            for name in dirs + files:
                os.utime(os.path.join(root, name), (ts, ts))
        os.utime(path, (ts, ts))

    def test_scan_stale_build_hashes_per_unit_and_superseded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            build = target / "debug" / "build" / "rg-http"
            alpha_old = build / "0000000000000001"
            alpha_new = build / "0000000000000002"
            beta_only = build / "0000000000000003"

            for h_dir, stem, size in (
                (alpha_old, "alpha", 100),
                (alpha_new, "alpha", 80),
                (beta_only, "beta", 60),
            ):
                out_dir = h_dir / "out"
                out_dir.mkdir(parents=True)
                (out_dir / f"{stem}-{h_dir.name}").write_bytes(b"x" * size)

            now = time.time()
            # All 3 hashes are stale (>3d), yet beta has only 1 hash so it MUST stay protected.
            self._set_tree_mtime(alpha_old, now - 10 * 86400)
            self._set_tree_mtime(alpha_new, now - 5 * 86400)
            self._set_tree_mtime(beta_only, now - 8 * 86400)

            res_stale = cargoy._scan_stale_build_hashes(target, now - 3 * 86400, include_superseded=False)
            self.assertEqual([r[2] for r in res_stale], [alpha_old])

            # Same-day (0.01d old) builds: default stale mode skips alpha_old, superseded removes it.
            self._set_tree_mtime(alpha_old, now - 120)
            self._set_tree_mtime(alpha_new, now - 10)
            self._set_tree_mtime(beta_only, now - 60)

            res_fresh = cargoy._scan_stale_build_hashes(target, now - 3 * 86400, include_superseded=False)
            self.assertEqual(res_fresh, [])

            res_sup = cargoy._scan_stale_build_hashes(target, now - 3 * 86400, include_superseded=True)
            self.assertEqual([r[2] for r in res_sup], [alpha_old])
            self.assertEqual(res_sup[0][3], 100)

    def test_doctor_parallel_probes_and_l1_zero_hit_advisory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / ".cargo").mkdir()
            (root / ".cargo" / "config.toml").write_text('[build]\nrustc-wrapper = "sccache"\n', encoding="utf-8")
            (root / "Cargo.toml").write_text(
                '[package]\nname = "demo"\nversion = "0.1.0"\n\n'
                '[profile.dev]\ndebug = "line-tables-only"\n\n'
                '[profile.dev.package."*"]\nopt-level = 2\ndebug = false\n',
                encoding="utf-8",
            )
            l0 = root / "l0"
            l0.mkdir()
            env = {
                "CARGO_HOME": str(root / "cargo_home"),
                "CARGO_INCREMENTAL": "0",
                "CARGOY_CONFIG": "",
                "AWS_ACCESS_KEY_ID": "test",
            }

            def _run_with_l1(l1_hits: int, l1_misses: int, cfg_path: str = "") -> dict[str, object]:
                probe = {
                    "ok": True,
                    "version": "0.23.0",
                    "location": "Multi-level (2 levels)",
                    "cache_size": 100,
                    "max_cache_size": 10000,
                    "non_cacheable_compilations": 0,
                    "not_cached": {},
                    "basedirs": [],
                    "hits": l1_hits + 10,
                    "misses": l1_misses,
                    "timeouts": 0,
                    "read_errors": 0,
                    "write_errors": 0,
                    "cache_errors": 0,
                    "levels": [
                        {"name": "L0 (disk)", "location": f'Local disk: "{l0}"', "hits": 10, "misses": l1_misses, "write_failures": 0},
                        {"name": "L1 (s3)", "location": "s3, name: sccache, prefix: /", "hits": l1_hits, "misses": l1_misses, "write_failures": 0},
                    ],
                }
                out = io.StringIO()
                with (
                    mock.patch.dict(os.environ, {**env, "CARGOY_CONFIG": cfg_path}, clear=False),
                    mock.patch("cargoy.get_git_worktrees", return_value=[]),
                    mock.patch(
                        "cargoy.shutil.which",
                        side_effect=lambda n: f"/usr/bin/{n}" if n in ("rustc", "cargo", "sccache") else None,
                    ),
                    mock.patch("cargoy.run_cmd_capture", return_value=(0, "rustc 1.100.1", "")),
                    mock.patch("cargoy._probe_sccache_stats", return_value=probe),
                    contextlib.redirect_stdout(out),
                ):
                    for k in ("RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "SCCACHE_ENDPOINT"):
                        os.environ.pop(k, None)
                    rc = cargoy.cmd_doctor(argparse.Namespace(dir=str(root), sizes=False, format="json"))
                self.assertEqual(rc, 0)
                return json.loads(out.getvalue())

            hit_zero = _run_with_l1(0, 25)
            codes = {a["code"] for a in hit_zero["advisories"]}
            self.assertIn("sccache-l1-zero-hit", codes)

            low_miss = _run_with_l1(0, 5)
            self.assertNotIn("sccache-l1-zero-hit", {a["code"] for a in low_miss["advisories"]})

            some_hits = _run_with_l1(1, 25)
            self.assertNotIn("sccache-l1-zero-hit", {a["code"] for a in some_hits["advisories"]})

            cfg = root / "cargoy.toml"
            cfg.write_text('[doctor]\nignore_advisories = ["sccache-l1-zero-hit"]\n', encoding="utf-8")
            ignored = _run_with_l1(0, 25, cfg_path=str(cfg))
            self.assertNotIn("sccache-l1-zero-hit", {a["code"] for a in ignored["advisories"]})

    def test_user_config_scan_roots_and_discover_repos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            scan = root / "workspace"
            repo_a = scan / "repo_a"
            member_a = repo_a / "crates" / "core"
            member_a.mkdir(parents=True)
            (repo_a / "Cargo.toml").write_text('[workspace]\nmembers = ["crates/core"]\n', encoding="utf-8")
            (member_a / "Cargo.toml").write_text('[package]\nname = "core"\nversion = "0.1.0"\n', encoding="utf-8")

            repo_b = scan / "app_b"
            (repo_b / ".git").mkdir(parents=True)
            (repo_b / "src-tauri").mkdir()
            (repo_b / "src-tauri" / "Cargo.toml").write_text('[package]\nname = "app"\nversion = "0.1.0"\n', encoding="utf-8")

            cfg = root / "cargoy.toml"
            cfg.write_text(f'[gc]\nscan_roots = [{json.dumps(str(scan))}]\n', encoding="utf-8")
            with mock.patch.dict(os.environ, {"CARGOY_CONFIG": str(cfg)}, clear=False):
                user_cfg = cargoy._load_user_config()
            self.assertEqual(user_cfg["scan_roots"], [str(scan)])

            repos = cargoy._discover_repos_under_roots([scan])
            self.assertEqual(set(repos), {repo_b, repo_a})

            # Plain `cargoy gc` without `--all`/`--scan-root` stays scoped to `--dir`
            (repo_a / "target").mkdir()
            out = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"CARGOY_CONFIG": str(cfg)}, clear=False),
                mock.patch("cargoy.get_git_worktrees", return_value=[]),
                contextlib.redirect_stdout(out),
            ):
                rc = cargoy.cmd_gc(
                    argparse.Namespace(
                        dir=str(repo_a),
                        stale_days=3.0,
                        apply=False,
                        format="json",
                        follow_symlinks_under=None,
                    )
                )
            self.assertEqual(rc, 0)
            payload = json.loads(out.getvalue())
            self.assertNotIn("multi_repo", payload)

    def test_gc_actual_disk_freed_in_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            main_wt = root / "main"
            stale_wt = root / "stale"
            (main_wt / "target").mkdir(parents=True)
            (stale_wt / "target" / "debug").mkdir(parents=True)
            (stale_wt / "target" / "debug" / "blob.bin").write_bytes(b"x" * 1024)
            self._set_tree_mtime(stale_wt / "target", time.time() - 5 * 86400)

            worktrees = [
                {"path": str(main_wt), "branch": "refs/heads/main"},
                {"path": str(stale_wt), "branch": "refs/heads/stale"},
            ]
            out = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"CARGOY_CONFIG": ""}, clear=False),
                mock.patch("cargoy.get_git_worktrees", return_value=worktrees),
                contextlib.redirect_stdout(out),
            ):
                os.environ.pop("CARGOY_FOLLOW_SYMLINKS_UNDER", None)
                rc = cargoy.cmd_gc(
                    argparse.Namespace(
                        dir=str(main_wt),
                        stale_days=3.0,
                        apply=True,
                        format="json",
                        follow_symlinks_under=None,
                    )
                )
            self.assertEqual(rc, 0)
            data = json.loads(out.getvalue())
            self.assertEqual(data["reclaimed_bytes"], 1024)
            self.assertIsInstance(data["actual_disk_freed_bytes"], int)
            self.assertGreaterEqual(data["actual_disk_freed_bytes"], 0)


class V08ForwardingStreamingAndGcTests(unittest.TestCase):
    @staticmethod
    def _backdate(path: Path, days: float = 5.0) -> None:
        old = time.time() - days * 86400
        for root, dirs, files in os.walk(path, topdown=False):
            for name in dirs + files:
                os.utime(os.path.join(root, name), (old, old))
        os.utime(path, (old, old))

    def test_forwarding_preserves_double_dash_for_test_clippy_nextest_and_build(self) -> None:
        seen_cmds: list[list[str]] = []

        def fake_stream(
            cmd: list[str],
            timeout: float | None = None,
            cwd: Path | None = None,
            **_kwargs: object,
        ) -> dict[str, object]:
            seen_cmds.append(cmd)
            return {
                "rc": 0,
                "stdout_lines": [],
                "stderr_text": "",
                "timed_out": False,
                "interrupted": False,
                "elapsed_s": 0.1,
            }

        cases = [
            (
                ["test", "-p", "rg-db", "--test", "projects_migration", "--timeout", "1200", "--", "--ignored", "--nocapture"],
                ["cargo", "test", "--message-format=json", "-p", "rg-db", "--test", "projects_migration", "--", "--ignored", "--nocapture"],
            ),
            (
                ["test", "--", "--ignored", "--nocapture"],
                ["cargo", "test", "--message-format=json", "--", "--ignored", "--nocapture"],
            ),
            (
                ["clippy", "--", "-D", "warnings"],
                ["cargo", "clippy", "--message-format=json", "--", "-D", "warnings"],
            ),
            (
                ["clippy", "--all-targets", "--", "-D", "warnings"],
                ["cargo", "clippy", "--message-format=json", "--all-targets", "--", "-D", "warnings"],
            ),
            (
                ["nextest", "--", "--ignored"],
                ["cargo", "nextest", "run", "--cargo-message-format=json", "--status-level=fail", "--", "--ignored"],
            ),
            (
                ["nextest", "-p", "rg-http", "--", "--ignored"],
                ["cargo", "nextest", "run", "--cargo-message-format=json", "--status-level=fail", "-p", "rg-http", "--", "--ignored"],
            ),
            (
                ["build", "-p", "foo"],
                ["cargo", "build", "--message-format=json", "-p", "foo"],
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "Cargo.toml").write_text('[package]\nname = "t"\nversion = "0.1.0"\n', encoding="utf-8")
            with (
                mock.patch("cargoy.shutil.which", return_value="/usr/bin/tool"),
                mock.patch("cargoy.get_git_worktrees", return_value=[]),
                mock.patch("cargoy._run_cargo_streaming", side_effect=fake_stream),
                mock.patch.dict(os.environ, {}, clear=False),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                os.environ.pop("NEXTEST_STATUS_LEVEL", None)
                for argv, expected in cases:
                    seen_cmds.clear()
                    rc = cargoy.main([argv[0], "--dir", str(root), *argv[1:]])
                    self.assertEqual(rc, 0, argv)
                    self.assertEqual(seen_cmds[-1], expected, argv)

    def test_unknown_subcommand_typo_hint(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                cargoy.main(["docker"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("did you mean `doctor`?", err.getvalue())

    def test_render_ai_output_elapsed_and_diagnostic_only_stats(self) -> None:
        clean_res = {
            "ok": True,
            "raw_bytes": 5000,
            "raw_diagnostic_bytes": 0,
            "raw_errors": 0,
            "folded_cascades": 0,
            "dupes_dropped": 0,
            "hidden_warnings": 0,
            "truncated_errors": 0,
            "errors": [],
            "warnings": [],
        }
        out_clean = cargoy.render_ai_output(clean_res, show_stats=True, cargo_rc=0, elapsed_s=1.82)
        self.assertIn("[cargoy] OK: 0 root err (1.8s)", out_clean)
        self.assertNotIn("->", out_clean)
        self.assertNotIn("%", out_clean)

        diag_res = cargoy.compress_cargo_json_stream([compiler_message()])
        diag_res["raw_bytes"] = 8000
        out_err = cargoy.render_ai_output(diag_res, show_stats=True, cargo_rc=101, elapsed_s=0.43)
        self.assertIn("[cargoy] FAIL: 1 root err (0.4s) |", out_err)
        self.assertIn("->", out_err)

    def test_streaming_lock_alert_heartbeat_and_quiet(self) -> None:
        script = (
            "import sys, time\n"
            "sys.stderr.write('   Blocking waiting for file lock on build directory\\n')\n"
            "sys.stderr.flush()\n"
            "time.sleep(0.28)\n"
        )
        err_live = io.StringIO()
        with contextlib.redirect_stderr(err_live):
            res = cargoy._run_cargo_streaming(
                [sys.executable, "-c", script],
                timeout=5.0,
                heartbeat=0.1,
                stream_progress=True,
            )
        self.assertEqual(res["rc"], 0)
        self.assertGreaterEqual(res["elapsed_s"], 0.2)
        live_text = err_live.getvalue()
        self.assertIn("[cargoy] Blocking waiting for file lock on build directory", live_text)
        self.assertIn("[cargoy] still running", live_text)

        err_quiet = io.StringIO()
        with contextlib.redirect_stderr(err_quiet):
            res_q = cargoy._run_cargo_streaming(
                [sys.executable, "-c", script],
                timeout=5.0,
                heartbeat=0.0,
                stream_progress=False,
            )
        self.assertEqual(res_q["rc"], 0)
        self.assertEqual(err_quiet.getvalue(), "")

    def test_gc_merged_only_match_and_target_lock_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            main_wt = root / "main"
            wt_merged = root / "wt-merged"
            wt_stale = root / "wt-stale"
            wt_busy = root / "wt-busy"
            for d in (main_wt, wt_merged, wt_stale, wt_busy):
                (d / "target" / "debug").mkdir(parents=True)
                (d / "target" / "debug" / "a.bin").write_bytes(b"x" * 16)
            self._backdate(wt_stale / "target", days=5.0)
            old_h = main_wt / "target" / "debug" / "build" / "demo" / "0000000000000001"
            new_h = main_wt / "target" / "debug" / "build" / "demo" / "0000000000000002"
            (old_h / "out").mkdir(parents=True)
            (old_h / "out" / "o").write_bytes(b"o" * 32)
            (new_h / "out").mkdir(parents=True)
            (new_h / "out" / "n").write_bytes(b"n" * 8)
            self._backdate(old_h, days=5.0)

            worktrees = [
                {"path": str(main_wt), "branch": "refs/heads/main"},
                {"path": str(wt_merged), "branch": "refs/heads/feat-merged"},
                {"path": str(wt_stale), "branch": "refs/heads/feat-stale"},
                {"path": str(wt_busy), "branch": "refs/heads/feat-busy"},
            ]

            busy_lock = wt_busy / "target" / ".cargo-lock"
            busy_lock.write_bytes(b"")
            main_lock = main_wt / "target" / "debug" / ".cargo-lock"
            main_lock.write_bytes(b"")

            open_fds: list[int] = []
            try:
                if cargoy.fcntl is not None:
                    for lf in (busy_lock, main_lock):
                        fd = os.open(str(lf), os.O_RDONLY)
                        cargoy.fcntl.flock(fd, cargoy.fcntl.LOCK_EX | cargoy.fcntl.LOCK_NB)
                        open_fds.append(fd)
                    self.assertTrue(cargoy._is_target_locked(wt_busy / "target"))
                    self.assertTrue(cargoy._is_target_locked(main_wt / "target"))
                    self.assertFalse(cargoy._is_target_locked(wt_merged / "target"))
                    lock_ctx = contextlib.nullcontext()
                else:
                    lock_ctx = mock.patch(
                        "cargoy._is_target_locked",
                        side_effect=lambda p: p.resolve() in {(wt_busy / "target").resolve(), (main_wt / "target").resolve()},
                    )

                def fake_merged(_cwd: Path, wt: dict[str, str], _main_ref: str) -> bool:
                    return wt["path"] in {str(wt_merged), str(wt_busy)}

                with (
                    lock_ctx,
                    mock.patch.dict(os.environ, {"CARGOY_CONFIG": ""}, clear=False),
                    mock.patch("cargoy.get_git_worktrees", return_value=worktrees),
                    mock.patch("cargoy._is_worktree_merged", side_effect=fake_merged),
                    mock.patch("cargoy._is_worktree_dirty", return_value=False),
                ):
                    os.environ.pop("CARGOY_FOLLOW_SYMLINKS_UNDER", None)
                    out_mo = io.StringIO()
                    with contextlib.redirect_stdout(out_mo):
                        rc = cargoy.cmd_gc(
                            argparse.Namespace(
                                dir=str(main_wt),
                                stale_days=3.0,
                                apply=False,
                                merged=False,
                                merged_only=True,
                                match_patterns=None,
                                sizes=False,
                                sweep_build_hashes=True,
                                sweep_incremental=False,
                                format="text",
                                prune=False,
                                follow_symlinks_under=None,
                            )
                        )
                    self.assertEqual(rc, 0)
                    txt = out_mo.getvalue()
                    self.assertIn("[MERGED] feat-merged", txt)
                    self.assertIn("[KEEP  ] feat-stale", txt)
                    self.assertIn("[BUSY  ] feat-busy", txt)
                    self.assertIn("Sweep skipped", txt)
                    self.assertIn("active Cargo build lock detected", txt)

                    out_match = io.StringIO()
                    with contextlib.redirect_stdout(out_match):
                        rc2 = cargoy.cmd_gc(
                            argparse.Namespace(
                                dir=str(main_wt),
                                stale_days=3.0,
                                apply=False,
                                merged=True,
                                merged_only=False,
                                match_patterns=["*merged*"],
                                sizes=False,
                                sweep_build_hashes=True,
                                sweep_incremental=False,
                                format="json",
                                prune=False,
                                follow_symlinks_under=None,
                            )
                        )
                    self.assertEqual(rc2, 0)
                    payload = json.loads(out_match.getvalue())
                    by_branch = {w["branch"]: w for w in payload["worktrees"]}
                    self.assertTrue(by_branch["feat-merged"]["selected"])
                    self.assertEqual(by_branch["feat-stale"]["status"], "filtered")
                    self.assertFalse(by_branch["feat-stale"]["selected"])
                    self.assertEqual(by_branch["feat-busy"]["status"], "filtered")
                    self.assertEqual(payload["build_hashes"], [])
            finally:
                for fd in open_fds:
                    if cargoy.fcntl is not None:
                        try:
                            cargoy.fcntl.flock(fd, cargoy.fcntl.LOCK_UN)
                        except OSError:
                            pass
                    try:
                        os.close(fd)
                    except OSError:
                        pass

                if cargoy.fcntl is not None:
                    self.assertFalse(cargoy._is_target_locked(wt_busy / "target"))


if __name__ == "__main__":
    unittest.main()
