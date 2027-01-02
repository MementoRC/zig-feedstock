#!/usr/bin/env python3
"""
Report-only probe: `zig build` for an app linking C system libraries from the
conda host prefix (models ncdu: ncurses + zstd via pkg-config).

One zig project serves every case (`-Dcase=<name>`), so the build runner
compiles once. Prints `REPORT zig-build-clink <case> link|run: ...` per case
and always exits 0; only a broken harness (no zig) exits non-zero.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from _test_utils import (
    EMULATED_TIMEOUT_S,
    _build_is_mac,
    _build_is_win,
    _run,
    resolve_test_prefix,
    setup_zig_global_cache_dir,
    timed_out,
)

setup_zig_global_cache_dir()

# Conda triplet of the arch $ZIG runs on; empty when it runs natively here.
_EXEC_TRIPLET = os.environ.get("ZIG_EXEC_TRIPLET", "")
_EXEC = _EXEC_TRIPLET or None
_BUILD_TIMEOUT_S = EMULATED_TIMEOUT_S if _EXEC else 900
_EXE_TIMEOUT_S = EMULATED_TIMEOUT_S if _EXEC else 60
_TIMEOUT_NOTE = "timeout under emulation" if _EXEC else "timeout"

# case -> (pkg-config/library name, pkg-config mode, also call newwin)
_LIBS = {
    "zlib": ("zlib", "force", False),
    "zstd": ("libzstd", "force", False),
    "ncursesw-pkgconfig": ("ncursesw", "force", True),
    "ncursesw-bare": ("ncursesw", "no", True),
}

_VERSION_FN = {
    "zlib": "zlibVersion",
    "zstd": "ZSTD_versionString",
    "ncursesw-pkgconfig": "curses_version",
    "ncursesw-bare": "curses_version",
}

BUILD_ZIG = """\
const std = @import("std");

pub fn build(b: *std.Build) void {
    const target = b.standardTargetOptions(.{});
    const optimize = b.standardOptimizeOption(.{});
    const name = b.option([]const u8, "case", "probe case to build") orelse return;
    const root_module = b.createModule(.{
        .root_source_file = b.path(b.fmt("main_{s}.zig", .{name})),
        .target = target,
        .optimize = optimize,
        .link_libc = true,
    });
@LIBS@
    const exe = b.addExecutable(.{ .name = "probe", .root_module = root_module });
    b.installArtifact(exe);
}
"""

MAIN_ZIG = """\
const std = @import("std");
@DECLS@
pub fn main() void {
@CALLS@
}
"""


def _build_source(cases: list[str]) -> str:
    lines = []
    for name in cases:
        lib, mode, _ = _LIBS[name]
        lines.append(
            f'    if (std.mem.eql(u8, name, "{name}")) '
            f'root_module.linkSystemLibrary("{lib}", .{{ .use_pkg_config = .{mode} }});'
        )
    return BUILD_ZIG.replace("@LIBS@", "\n".join(lines))


def _main_source(name: str) -> str:
    fn = _VERSION_FN[name]
    decls = [f"extern fn {fn}() [*:0]const u8;"]
    calls = [f'    std.debug.print("{name} version: {{s}}\\n", .{{{fn}()}});']
    if _LIBS[name][2]:
        decls.append("extern fn newwin(c_int, c_int, c_int, c_int) ?*anyopaque;")
        calls.insert(0, "    _ = newwin(0, 0, 0, 0);")
    return MAIN_ZIG.replace("@DECLS@", "\n".join(decls)).replace("@CALLS@", "\n".join(calls))


def _find_zig() -> str | None:
    env_zig = os.environ.get("ZIG")
    if env_zig:
        return env_zig
    for name in ("zig", os.environ.get("CONDA_ZIG_BUILD"), os.environ.get("CONDA_ZIG_HOST")):
        found = name and shutil.which(name)
        if found:
            return found
    bindir = "Library/bin" if _build_is_win else "bin"
    prefix = resolve_test_prefix(bindir)
    cand = prefix / bindir / ("zig.exe" if _build_is_win else "zig")
    return str(cand) if cand.is_file() else None


def _find_pkg_config(prefix: Path) -> str | None:
    bindir = "Library/bin" if _build_is_win else "bin"
    roots = [os.environ.get("BUILD_PREFIX"), os.environ.get("PREFIX"), str(prefix)]
    for root in filter(None, roots):
        for exe in ("pkg-config", "pkgconf"):
            cand = Path(root) / bindir / (exe + (".exe" if _build_is_win else ""))
            if cand.is_file():
                return str(cand)
    return None


def _tail(text: str) -> str:
    return "\n".join(text.splitlines()[-15:])


@contextmanager
def _env(updates: dict[str, str | None]):
    saved = {k: os.environ.get(k) for k in updates}
    for k, v in updates.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _rpath_state(exe: Path) -> str:
    """'yes', 'no' or 'unknown' for an rpath entry in the built binary."""
    try:
        if _build_is_mac:
            tool, args = shutil.which("otool"), ["-l"]
        else:
            tool = shutil.which("readelf") or shutil.which("objdump")
            args = ["-d"] if tool and Path(tool).name.startswith("readelf") else ["-p"]
        if not tool or _build_is_win:
            return "unknown"
        r = _run([tool, *args, str(exe)], timeout=60)
        if timed_out(r) or r.returncode != 0:
            return "unknown"
        if _build_is_mac:
            found = any(ln.split()[:2] == ["cmd", "LC_RPATH"] for ln in r.stdout.splitlines())
        else:
            found = bool(re.search(r"\b(RUNPATH|RPATH)\b", r.stdout))
        return "yes" if found else "no"
    except Exception:
        return "unknown"


def _exe_passes(name: str, exe: Path, cwd: str) -> tuple[bool, str]:
    """(passed, why-not) for one run of the built probe."""
    r = _run([str(exe)], cwd=cwd, timeout=_EXE_TIMEOUT_S, target=_EXEC)
    if timed_out(r):
        return False, _TIMEOUT_NOTE
    text = r.stdout + r.stderr
    found = re.search(rf"^{re.escape(name)} version:[ \t]*(\S.*)$", text, re.M)
    if r.returncode == 0 and found:
        return True, ""
    return False, f"rc={r.returncode}"


def _run_verdict(name: str, exe: Path, cwd: str, libdir: Path) -> str:
    clear = {k: None for k in os.environ if k == "LD_LIBRARY_PATH" or k.startswith("DYLD_")}
    with _env(clear):
        ok, why = _exe_passes(name, exe, cwd)
    if ok:
        return "PASS"
    if why == _TIMEOUT_NOTE:
        return f"FAIL ({why})"
    if _build_is_win:
        return "FAIL"
    var = "DYLD_FALLBACK_LIBRARY_PATH" if _build_is_mac else "LD_LIBRARY_PATH"
    with _env({**clear, var: str(libdir)}):
        ok, _ = _exe_passes(name, exe, cwd)
    if not ok:
        return "FAIL"
    state = _rpath_state(exe)
    if state == "no":
        return "PASS (needs library path; no rpath)"
    if state == "yes":
        return "PASS (needs library path; rpath present)"
    return "PASS (needs library path; rpath: unknown)"


def _link_stage(name: str, zig: str, tdp: Path, libroot: Path, target: str) -> Path | None:
    """Print exactly one `link:` verdict; return the built exe on PASS."""
    out = tdp / "out" / name
    exe = out / "bin" / ("probe.exe" if _build_is_win else "probe")
    detail = ""
    try:
        args = [zig, "build", f"-Dcase={name}", "--prefix", str(out),
                "--search-prefix", str(libroot), "-Dcpu=baseline"]
        if target:
            args.append(f"-Dtarget={target}")
        r = _run(args, cwd=str(tdp), timeout=_BUILD_TIMEOUT_S, target=_EXEC)
        if timed_out(r):
            verdict = f"FAIL ({_TIMEOUT_NOTE})"
        elif r.returncode != 0 or not exe.is_file():
            verdict = f"FAIL zig build rc={r.returncode}"
            detail = _tail(r.stderr)
        else:
            verdict = "PASS"
    except Exception as exc:
        verdict = f"FAIL {type(exc).__name__}: {exc}"
    print(f"REPORT zig-build-clink {name} link: {verdict}")
    if detail:
        print(detail)
    return exe if verdict == "PASS" else None


def _run_stage(name: str, exe: Path | None, cwd: str, libdir: Path) -> None:
    """Print exactly one `run:` verdict (SKIP when the link failed)."""
    if exe is None:
        verdict = "SKIP"
    else:
        try:
            verdict = _run_verdict(name, exe, cwd, libdir)
        except Exception as exc:
            verdict = f"FAIL {type(exc).__name__}: {exc}"
    print(f"REPORT zig-build-clink {name} run: {verdict}")


def _note_macos(libroot: Path) -> None:
    dylib = libroot / "lib" / "libncursesw.dylib"
    otool = shutil.which("otool")
    if not otool or not dylib.exists():
        print("NOTE zig-build-clink reexport: unknown")
        return
    r = _run([otool, "-l", str(dylib.resolve())], timeout=60)
    if timed_out(r) or r.returncode != 0:
        print("NOTE zig-build-clink reexport: unknown")
        return
    has = False
    in_reexport = False
    for line in r.stdout.splitlines():
        parts = line.split()
        if parts[:1] == ["cmd"]:
            in_reexport = parts[1:2] == ["LC_REEXPORT_DYLIB"]
        elif in_reexport and parts[:1] == ["name"] and "tinfo" in line:
            has = True
    print(f"NOTE zig-build-clink reexport: {'yes' if has else 'no'}")


def _note_linux(libroot: Path) -> None:
    so = libroot / "lib" / "libncursesw.so"
    if not so.exists():
        print("NOTE zig-build-clink libncursesw.so: missing")
        return
    data = so.read_bytes()[:65536]
    if data.startswith(b"\x7fELF"):
        kind = "elf"
    else:
        text = re.sub(r"/\*.*?\*/", "", data.decode("utf-8", errors="replace"), flags=re.S)
        lines = [ln.strip() for ln in text.splitlines() if not ln.lstrip().startswith("#")]
        script = any("INPUT(" in ln or "GROUP(" in ln for ln in lines)
        kind = "ld-script" if script else "no"
    print(f"NOTE zig-build-clink libncursesw.so: {kind}")


def _note_ncurses_link(libroot: Path) -> None:
    try:
        (_note_macos if _build_is_mac else _note_linux)(libroot)
    except Exception:
        print("NOTE zig-build-clink inspection: unknown")


def main() -> int:
    print("=== zig build C-system-library link probe (report only) ===")
    if not os.environ.get("EXPECTED_ZIG_TARGET"):
        print("SKIP zig-build-clink: EXPECTED_ZIG_TARGET not set")
        return 0
    zig = _find_zig()
    if not zig:
        print("zig-build-clink: harness error, zig executable not found")
        return 1
    print(f"  zig = {zig}")
    prefix = resolve_test_prefix("Library/bin" if _build_is_win else "bin")
    libroot = prefix / "Library" if _build_is_win else prefix
    target = os.environ["EXPECTED_ZIG_TARGET"]
    print(f"  target = {target}")
    if _EXEC:
        print(f"  emulated via {_EXEC}")
    cases = ["zlib", "zstd"] if _build_is_win else list(_LIBS)
    if not _build_is_win:
        _note_ncurses_link(libroot)
    pkg_config = _find_pkg_config(prefix)
    if not pkg_config:
        print("NOTE zig-build-clink pkg-config: not found")
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        (tdp / "build.zig").write_text(_build_source(cases))
        for name in cases:
            (tdp / f"main_{name}.zig").write_text(_main_source(name))
        (tdp / "cache").mkdir()
        (tdp / "gcache").mkdir()
        pc = os.pathsep.join(str(libroot / p) for p in ("lib/pkgconfig", "share/pkgconfig"))
        env_keys: dict[str, str | None] = {
            "ZIG_GLOBAL_CACHE_DIR": str(tdp / "gcache"),
            "ZIG_LOCAL_CACHE_DIR": str(tdp / "cache"),
            "PKG_CONFIG_PATH": None,
            "PKG_CONFIG_LIBDIR": pc,
            "PKG_CONFIG": pkg_config,
        }
        with _env(env_keys):
            for name in cases:
                exe = _link_stage(name, zig, tdp, libroot, target)
                _run_stage(name, exe, str(tdp), libroot / "lib")
    return 0


if __name__ == "__main__":
    sys.exit(main())
