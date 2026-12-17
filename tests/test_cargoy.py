"""Unit tests for cargoy (stdlib unittest, no third-party dependencies)."""

from __future__ import annotations

import json
import os
import tempfile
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
            compiler_message(code="E0308", line=10),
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


if __name__ == "__main__":
    unittest.main()
