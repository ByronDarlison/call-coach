#!/usr/bin/env bash
# Check the tracked source tree with the pinned type checkers.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

# Python handles NUL-delimited Git paths and diagnostic reconciliation without
# depending on jq, GNU utilities, or Bash versions newer than macOS ships.
python3 - <<'PY'
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path

root = Path.cwd()
findings = Counter()


def run(command):
    return subprocess.run(command, capture_output=True, text=True, check=False)


def pinned_tool(name, version):
    if name == "tsc":
        binary = root / "node_modules" / ".bin" / name
        if not binary.is_file():
            raise RuntimeError(f"{name} is missing. Install typescript@7.1.2 and @types/node@22.20.8 in the repository root.")
        command = [str(binary)]
    elif shutil.which(name):
        command = [name]
    else:
        raise RuntimeError(f"{name} {version} is missing. Install the pinned dependencies from the Type check workflow.")
    result = run([*command, "--version"])
    prefix = "mypy" if name == "mypy" else "Version"
    if result.returncode or result.stdout.split()[:2] != [prefix, version]:
        raise RuntimeError(
            f"Expected {name} {version}; version check returned "
            f"{result.stdout.strip()} {result.stderr.strip()}"
        )
    return command


def tracked_sources():
    result = subprocess.run(
        ["git", "ls-files", "--cached", "-z"], capture_output=True, check=True
    )
    python, javascript = [], []
    for filename in sorted(set(os.fsdecode(result.stdout).split("\0")) - {""}):
        if "node_modules" in Path(filename).parts:
            continue  # Installed or vendored Node dependencies.
        path = Path(filename)
        if path.suffix in {".py", ".pyi"}:
            python.append(filename)
        elif path.suffix in {".js", ".mjs", ".cjs", ".ts"}:
            javascript.append(filename)
    return python, javascript


def diagnostic(tool, filename, code, line, message, paths):
    filename = Path(filename).resolve().relative_to(root).as_posix()
    if filename not in paths:
        raise RuntimeError(
            f"{tool} reported a diagnostic outside its tracked inputs: {filename}"
        )
    findings[tool, filename, code] += 1
    print(f"{tool}: {filename}:{line}: {code}: {message}")


def check_status(tool, result, count, error_statuses):
    if result.stderr:
        raise RuntimeError(f"{tool} failed to run: {result.stderr}")
    if result.returncode not in (0, *error_statuses):
        raise RuntimeError(
            f"{tool} failed to run (exit {result.returncode}): {result.stdout}"
        )
    if bool(result.returncode) != bool(count):
        raise RuntimeError(f"{tool} exit status disagrees with its diagnostic count")


def check_mypy(command, paths):
    if not paths:
        print("mypy: 0 files")
        return
    result = run(
        [
            *command,
            "--config-file=",
            "--no-color-output",
            "--no-incremental",
            "--cache-dir=/dev/null",
            "--",
            *paths,
        ]
    )
    count = 0
    summary = None
    for line in result.stdout.splitlines():
        match = re.fullmatch(r"(.+):(\d+): error: (.+?)\s+\[([a-z][a-z0-9-]*)\]", line)
        if match:
            filename, number, message, code = match.groups()
            diagnostic("mypy", filename, code, number, message, paths)
            count += 1
        elif re.fullmatch(r".+:\d+: note: .*", line):
            continue
        elif re.fullmatch(
            r"Found \d+ errors? in \d+ files? \(checked \d+ source files?\)", line
        ) or re.fullmatch(r"Success: no issues found in \d+ source files?", line):
            if summary is not None:
                raise RuntimeError("mypy returned multiple summaries")
            summary = line
        else:
            raise RuntimeError(f"Unrecognised mypy output: {line}")
    check_status("mypy", result, count, (1,))
    error_files = len({filename for tool, filename, _ in findings if tool == "mypy"})
    if count:
        expected = (
            f"Found {count} error{'s' if count != 1 else ''} in "
            f"{error_files} file{'s' if error_files != 1 else ''} "
            f"(checked {len(paths)} source file{'s' if len(paths) != 1 else ''})"
        )
    else:
        expected = f"Success: no issues found in {len(paths)} source file{'s' if len(paths) != 1 else ''}"
    if summary != expected:
        raise RuntimeError(
            f"mypy summary disagrees with its diagnostics or input count: {summary}"
        )
    print(f"mypy: {len(paths)} files, {count} errors")


def check_tsc(command, paths):
    if not paths:
        print("tsc: 0 files")
        return
    # Inherit the root configuration and give tsc the exact Git file list.
    # A glob alone could also pick up untracked local files.
    with tempfile.TemporaryDirectory(prefix=".typecheck-", dir=root) as directory:
        config = Path(directory) / "tsconfig.json"
        config.write_text(
            json.dumps(
                {
                    "extends": "../tsconfig.json",
                    "files": [f"../{filename}" for filename in paths],
                    "include": [],
                }
            )
        )
        result = run(
            [
                *command,
                "--noEmit",
                "-p",
                str(config),
                "--pretty",
                "false",
                "--listFiles",
            ]
        )
    count = 0
    checked = set()
    for line in result.stdout.splitlines():
        match = re.fullmatch(r"(.+)\((\d+),\d+\): error (TS[0-9]{4,5}): (.*)", line)
        if match:
            filename, number, code, message = match.groups()
            diagnostic("tsc", filename, code, number, message, paths)
            count += 1
        elif Path(line).is_absolute() and Path(line).is_file():
            checked.add(Path(line).resolve())
        elif count and line.startswith("  "):
            continue  # Continuation of a multiline type diagnostic.
        else:
            raise RuntimeError(f"Unrecognised tsc output: {line}")
    check_status("tsc", result, count, (1, 2))
    missing = {root / filename for filename in paths} - checked
    if missing:
        raise RuntimeError(
            f"tsc did not check tracked files: {sorted(str(f) for f in missing)}"
        )
    print(f"tsc: {len(paths)} files, {count} errors")


def reconcile_baseline(python, javascript):
    entries = json.loads(Path("typecheck-baseline.json").read_text())
    if not isinstance(entries, list):
        raise TypeError("typecheck-baseline.json must contain a list of entries")
    sources = {"mypy": set(python), "tsc": set(javascript)}
    codes = {"mypy": r"[a-z][a-z0-9-]*", "tsc": r"TS[0-9]{4,5}"}
    today = datetime.now(timezone.utc).date()
    expected = Counter()
    failed = False
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {
            "tool",
            "file",
            "code",
            "count",
            "reason",
            "issue",
            "expires",
        }:
            raise ValueError(f"Invalid baseline entry: {entry}")
        tool, filename, code = (entry[field] for field in ("tool", "file", "code"))
        key = (tool, filename, code)
        count = entry["count"]
        expiry = date.fromisoformat(entry["expires"])
        if (
            tool not in sources
            or filename not in sources[tool]
            or not re.fullmatch(codes[tool], code)
            or type(count) is not int
            or count <= 0
            or not entry["reason"].strip()
            or not re.fullmatch(
                r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+#[1-9]\d*", entry["issue"]
            )
            or expiry.isoformat() != entry["expires"]
            or expiry > date(2027, 3, 31)
            or key in expected
        ):
            raise ValueError(f"Invalid or duplicate baseline entry: {entry}")
        expected[key] = count
        if today > expiry:
            print(
                f"Expired baseline: {tool} {filename} {code} ({expiry})",
                file=sys.stderr,
            )
            failed = True
    for key in sorted(findings.keys() | expected.keys()):
        actual, allowed = findings[key], expected[key]
        if actual > allowed:
            print(
                f"Unbaselined error: {' '.join(key)} (found {actual}, baseline {allowed})",
                file=sys.stderr,
            )
            failed = True
        elif actual < allowed:
            print(
                f"Stale baseline: {' '.join(key)} (found {actual}, baseline {allowed})",
                file=sys.stderr,
            )
            failed = True
    print(f"Baseline: {len(expected)} entries, {sum(expected.values())} allowed errors")
    return not failed


def main():
    mypy = pinned_tool("mypy", "2.5.0")
    tsc = pinned_tool("tsc", "7.1.2")
    python, javascript = tracked_sources()
    check_mypy(mypy, python)
    check_tsc(tsc, javascript)
    if reconcile_baseline(python, javascript):
        print("Type check: PASS")
        return 0
    print("Type check: FAIL", file=sys.stderr)
    return 1


try:
    sys.exit(main())
except (
    OSError,
    subprocess.CalledProcessError,
    RuntimeError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
) as exc:
    print(f"Type check: FAIL: {exc}", file=sys.stderr)
    sys.exit(1)
PY
