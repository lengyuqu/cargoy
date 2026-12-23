"""Unit tests for cargoy (stdlib unittest, no third-party dependencies)."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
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
        with mock.patch.dict(os.environ, env, clear=False):
            for key in ("RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "CARGO_INCREMENTAL"):
                os.environ.pop(key, None)
            chain = cargoy.cargo_config_chain(root)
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


if __name__ == "__main__":
    unittest.main()
