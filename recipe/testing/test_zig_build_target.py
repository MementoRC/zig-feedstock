#!/usr/bin/env python3
"""ZIG_BUILD_TARGET must drive a plain `zig build -Dtarget=...` end to end."""

from __future__ import annotations

import errno
import os
import re
import sys
import tempfile
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from _test_utils import (
    EMULATED_TIMEOUT_S,
    FAIL,
    PASS,
    SKIP,
    _results,
    _run,
    print_summary,
    setup_zig_global_cache_dir,
    timed_out,
)

# Conda triplet of the arch $ZIG runs on; empty when it runs natively here.
_EXEC_TRIPLET = os.environ.get("ZIG_EXEC_TRIPLET", "")
_TRIPLET = _EXEC_TRIPLET if os.environ.get("QEMU_EXECVE") else ""

_BUILD_ZIG = """\
const std = @import("std");

pub fn build(b: *std.Build) void {
    const target = b.standardTargetOptions(.{});
    const optimize = b.standardOptimizeOption(.{});
    const exe = b.addExecutable(.{
        .name = "hello",
        .root_module = b.createModule(.{
            .root_source_file = b.path("main.zig"),
            .target = target,
            .optimize = optimize,
        }),
    });
    b.installArtifact(exe);
}
"""

_MAIN_ZIG = "pub fn main() void {}\n"


def _expected_target() -> str:
    """Recipe-computed triple, with the osx deployment-target override applied."""
    exp = os.environ.get("EXPECTED_ZIG_BUILD_TARGET", "")
    deploy = os.environ.get("MACOSX_DEPLOYMENT_TARGET", "")
    m = re.fullmatch(r"(.+?-macos)(?:\.[^-]+)?(-.+)?", exp)
    if deploy and m:
        major = deploy.split(".")[0]
        if m.group(1).startswith("aarch64-") and (not major.isdigit() or int(major) < 11):
            deploy = "11.0"
        return f"{m.group(1)}.{deploy}{m.group(2) or ''}"
    return exp


def _probe_zig(zig: str) -> str | None:
    """None if `zig version` works; 'noexec' if it cannot execute; else a detail."""
    try:
        r = _run([zig, "version"], timeout=60, target=_TRIPLET or None)
    except OSError as e:
        if e.errno == errno.ENOEXEC:
            return "noexec"
        return f"{type(e).__name__}: {e}"
    if timed_out(r):
        return "timeout"
    return None if r.returncode == 0 else f"rc={r.returncode} {r.stderr[:500]}"


def main() -> int:
    print("--- ZIG_BUILD_TARGET ---")
    setup_zig_global_cache_dir()

    target = os.environ.get("ZIG_BUILD_TARGET", "")
    if target:
        PASS("ZIG_BUILD_TARGET is set", target)
    else:
        FAIL("ZIG_BUILD_TARGET is set")
        print_summary()
        return 1

    expected = _expected_target()
    if not expected:
        FAIL("EXPECTED_ZIG_BUILD_TARGET is set")
    elif target == expected:
        PASS("ZIG_BUILD_TARGET matches expected", target)
    else:
        FAIL("ZIG_BUILD_TARGET matches expected", f"{target} != {expected}")
    if _results["FAIL"]:
        print_summary()
        return 1

    zig = os.environ.get("ZIG", "")
    if not zig:
        FAIL("$ZIG is set")
        print_summary()
        return 1
    probe = _probe_zig(zig)
    if probe is not None:
        if probe == "noexec" and os.environ.get("ZIG_TEST_CROSS_HOST") == "1":
            SKIP("zig build -Dtarget", "$ZIG cannot execute on this runner")
            print_summary()
            return 0
        FAIL("zig version", probe)
        print_summary()
        return 1

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "build.zig").write_text(_BUILD_ZIG)
        (root / "main.zig").write_text(_MAIN_ZIG)
        out = root / "out"
        os.environ["ZIG_LOCAL_CACHE_DIR"] = str(root / "local-cache")
        os.environ["ZIG_GLOBAL_CACHE_DIR"] = str(root / "global-cache")

        exe = out / "bin" / ("hello.exe" if "windows" in target else "hello")
        if _EXEC_TRIPLET:
            # Emulated: skip compiling the build runner, which exceeds any timeout.
            mode = "build-exe, emulated"
            exe.parent.mkdir(parents=True, exist_ok=True)
            label = "zig build-exe -target $ZIG_BUILD_TARGET"
            cmd = [zig, "build-exe", "-target", target, "-mcpu=baseline",
                   "main.zig", f"-femit-bin={exe}"]
            timeout = EMULATED_TIMEOUT_S
        else:
            mode = "zig build"
            label = "zig build -Dtarget=$ZIG_BUILD_TARGET"
            cmd = [zig, "build", f"-Dtarget={target}", "--prefix", str(out)]
            timeout = 600
        r = _run(cmd, cwd=root, timeout=timeout, target=_TRIPLET or None)
        if timed_out(r) or r.returncode != 0:
            FAIL(label, f"rc={r.returncode} stderr={r.stderr[:2000]}")
        else:
            if exe.is_file():
                PASS(f"{label} installs executable")
                same_arch = (os.environ.get("CONDA_ZIG_BUILD", "")
                             == os.environ.get("CONDA_ZIG_HOST", ""))
                if not same_arch:
                    SKIP("built executable runs", "target differs from the build machine")
                elif _EXEC_TRIPLET:
                    SKIP("built executable runs", f"needs emulation ({_EXEC_TRIPLET})")
                else:
                    rr = _run([str(exe)], cwd=root, timeout=60)
                    if rr.returncode == 0:
                        PASS("built executable runs")
                    else:
                        FAIL("built executable runs", f"rc={rr.returncode}")
            else:
                FAIL("zig build installs executable", f"{exe} missing")

    print_summary()
    if _results["FAIL"]:
        return 1
    print(f"zig build target: OK {target} ({mode})" if mode != "zig build"
          else f"zig build target: OK {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
