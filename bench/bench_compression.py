#!/usr/bin/env python3
"""Reproducible compression benchmark for cargoy (stdlib only).

Creates a throwaway crate with seeded compile errors, runs raw
`cargo check --message-format=json` and `cargoy.py check`, then reports
byte sizes and warm-cache wall-clock timings. Does not depend on any
machine-specific cargo config: CARGO_HOME is isolated under a temp dir.

Usage:
    python3 bench/bench_compression.py [--runs 3] [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CARGOY_PY = REPO / "cargoy.py"

MANIFEST = """[package]
name = "cargoy_bench"
version = "0.1.0"
edition = "2021"
"""

SCENARIOS: dict[str, str] = {
    "mirrored-e0308": (
        "fn main() {\n"
        "    let a: String = 1;\n"
        "    let b: String = 2;\n"
        '    println!("{}{}", a, b);\n'
        "}\n"
    ),
    "distinct-e0308": (
        "fn main() {\n"
        "    let a: String = 1;\n"
        "    let b: bool = 2;\n"
        "    let c: u8 = 3;\n"
        '    println!("{}{}{}", a, b, c);\n'
        "}\n"
    ),
    "clean": 'fn main() {\n    println!("ok");\n}\n',
}


def isolated_env(cargo_home: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["CARGO_HOME"] = str(cargo_home)
    env["CARGO_NET_OFFLINE"] = "true"
    for key in ("RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "CARGO_INCREMENTAL", "RUSTFLAGS"):
        env.pop(key, None)
    return env


def run(cmd: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, bytes, float]:
    started = time.perf_counter()
    proc = subprocess.run(cmd, cwd=str(cwd), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return proc.returncode, proc.stdout, elapsed_ms


def diagnostic_bytes(stdout: bytes) -> int:
    total = 0
    for raw_line in stdout.decode("utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("reason") == "compiler-message":
            total += len(line.encode("utf-8"))
    return total


def median_ms(values: list[float]) -> float:
    return statistics.median(values) if values else 0.0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=3, help="Warm timing runs per scenario (default: 3).")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of markdown.")
    args = parser.parse_args()

    if not (shutil.which("cargo") and shutil.which("rustc")):
        print("cargo/rustc not found on PATH; skipping benchmark.")
        return 0

    results: list[dict[str, object]] = []
    with tempfile.TemporaryDirectory(prefix="cargoy_bench_") as tmp:
        root = Path(tmp)
        crate = root / "crate"
        (crate / "src").mkdir(parents=True)
        (crate / "Cargo.toml").write_text(MANIFEST, encoding="utf-8")
        env = isolated_env(root / "cargo_home")
        cargo = ["cargo", "check", "--message-format=json"]
        cargoy_ai = [sys.executable, "-B", str(CARGOY_PY), "check", "--no-stats"]
        cargoy_json = [sys.executable, "-B", str(CARGOY_PY), "check", "--format", "json"]

        for name, source in SCENARIOS.items():
            (crate / "src" / "main.rs").write_text(source, encoding="utf-8")
            # Warm the build so timings reflect steady-state feedback latency.
            run(cargo, crate, env)

            raw_rc, raw_out, _ = run(cargo, crate, env)
            ai_rc, ai_out, _ = run(cargoy_ai, crate, env)
            json_rc, json_out, _ = run(cargoy_json, crate, env)
            if ai_rc != raw_rc or json_rc != raw_rc:
                print(
                    f"exit code mismatch for {name}: raw={raw_rc} ai={ai_rc} json={json_rc}",
                    file=sys.stderr,
                )
                return 1

            raw_ms: list[float] = []
            cargoy_ms: list[float] = []
            for _ in range(max(1, args.runs)):
                raw_ms.append(run(cargo, crate, env)[2])
                cargoy_ms.append(run(cargoy_ai, crate, env)[2])

            diag_b = diagnostic_bytes(raw_out)
            ai_b = len(ai_out.rstrip(b"\n"))
            json_b = len(json_out.rstrip(b"\n"))
            reduction = round((1.0 - ai_b / diag_b) * 100.0, 1) if diag_b else None
            results.append(
                {
                    "scenario": name,
                    "raw_json_bytes": len(raw_out),
                    "diagnostic_json_bytes": diag_b,
                    "cargoy_ai_bytes": ai_b,
                    "cargoy_json_bytes": json_b,
                    "reduction_pct": reduction,
                    "raw_median_ms": round(median_ms(raw_ms), 1),
                    "cargoy_median_ms": round(median_ms(cargoy_ms), 1),
                    "overhead_ms": round(median_ms(cargoy_ms) - median_ms(raw_ms), 1),
                    "exit_code": raw_rc,
                }
            )
            print(f"measured {name}: ai_bytes={ai_b} reduction={reduction}%", file=sys.stderr)

    if args.json:
        print(json.dumps({"cargoy_version": _version(), "results": results}, ensure_ascii=False, indent=2))
        return 0

    print(f"cargoy {_version()} benchmark (median of {args.runs} warm runs)")
    print()
    print("| Scenario | Raw cargo JSON | Diagnostic JSON | cargoy AI output | Reduction | cargoy JSON |")
    print("|---|---:|---:|---:|---:|---:|")
    for r in results:
        pct = f"-{r['reduction_pct']}%" if r["reduction_pct"] is not None else "n/a"
        print(
            f"| {r['scenario']} | {r['raw_json_bytes']} B | {r['diagnostic_json_bytes']} B | "
            f"{r['cargoy_ai_bytes']} B | {pct} | {r['cargoy_json_bytes']} B |"
        )
    print()
    print("| Scenario | raw cargo (median) | cargoy check (median) | overhead |")
    print("|---|---:|---:|---:|")
    for r in results:
        print(
            f"| {r['scenario']} | {r['raw_median_ms']} ms | {r['cargoy_median_ms']} ms | +{r['overhead_ms']} ms |"
        )
    return 0


def _version() -> str:
    sys.path.insert(0, str(REPO))
    try:
        import cargoy  # type: ignore

        return cargoy.VERSION
    finally:
        sys.path.pop(0)


if __name__ == "__main__":
    raise SystemExit(main())
