#!/usr/bin/env bash
# Check the tracked source tree with the pinned standard linters.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

# Python handles NUL-delimited Git paths and structured diagnostics without
# depending on jq, GNU utilities, or Bash versions newer than macOS ships.
python3 - <<'PY'
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path

root = Path.cwd()
findings = Counter()


def run(command):
    return subprocess.run(command, capture_output=True, text=True, check=False)


def pinned_tool(name, version, fallback=None):
    if fallback is None:
        binary = root / "lint" / "node_modules" / ".bin" / name
        if not binary.is_file():
            raise RuntimeError(f"{name} is missing. Run npm ci --prefix lint.")
        command = [str(binary)]
    elif shutil.which(name):
        command = [name]
    elif shutil.which("uvx"):
        command = fallback
    else:
        raise RuntimeError(f"{name} {version} is missing. Install it or uvx.")
    result = run([*command, "--version"])
    if result.returncode or version not in result.stdout.split():
        raise RuntimeError(
            f"Expected {name} {version}; version check returned "
            f"{result.stdout.strip()} {result.stderr.strip()}"
        )
    return command


def tracked_sources():
    result = subprocess.run(
        ["git", "ls-files", "--cached", "-z"], capture_output=True, check=True
    )
    python, shell, javascript = [], [], []
    shell_shebang = re.compile(
        rb"^#!\s*(?:\S*/)?(?:env\s+(?:-S\s+)?(?:\S*/)?)?(?:sh|bash)(?:\s|$)"
    )
    files = set(os.fsdecode(result.stdout).split("\0")) - {""}
    files.update(['lint/eslint.config.mjs', 'scripts/lint.sh', 'tests/lint/test_lint_planted_faults.py'])
    for filename in sorted(files):
        path = Path(filename)
        if path.is_symlink():
            continue  # The tracked target is checked at its own path.
        if path.suffix in {".py", ".pyi"}:
            python.append(filename)
        elif path.suffix in {".js", ".mjs", ".cjs"}:
            javascript.append(filename)
        elif path.suffix == ".sh":
            shell.append(filename)
        elif path.suffix in {"", ".command"} and path.is_file():
            with path.open("rb") as stream:
                if shell_shebang.match(stream.readline(4096)):
                    shell.append(filename)
    return python, shell, javascript


def diagnostic(tool, filename, rule, line, message):
    filename = Path(filename).resolve().relative_to(root).as_posix()
    findings[tool, filename, rule] += 1
    print(f"{tool}: {filename}:{line}: {rule}: {message}")


def structured_check(tool, command, paths):
    if not paths:
        print(f"{tool}: 0 files")
        return
    result = run([*command, "--", *paths])
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    if result.returncode not in (0, 1):
        raise RuntimeError(
            f"{tool} failed to run (exit {result.returncode}): {result.stdout}"
        )
    records = json.loads(result.stdout)
    if not isinstance(records, list):
        raise TypeError(f"{tool} returned invalid diagnostics")
    before = sum(findings.values())
    for record in records:
        if tool == "eslint":
            for message in record["messages"]:
                diagnostic(
                    tool,
                    record["filePath"],
                    message["ruleId"] or "fatal-or-directive",
                    message.get("line", 1),
                    message["message"],
                )
        elif tool == "shellcheck":
            diagnostic(
                tool,
                record["file"],
                f"SC{record['code']}",
                record["line"],
                record["message"],
            )
        else:
            diagnostic(
                tool,
                record["filename"],
                record["code"],
                record["location"]["row"],
                record["message"],
            )
    count = sum(findings.values()) - before
    if bool(result.returncode) != bool(count):
        raise RuntimeError(f"{tool} exit status disagrees with its diagnostic count")
    print(f"{tool}: {len(paths)} files, {count} findings")


def check_prettier(command, paths):
    if not paths:
        print("prettier: 0 files")
        return
    result = run([*command, "--check", "--", *paths])
    print(result.stdout, end="")
    print(result.stderr, end="", file=sys.stderr)
    if result.returncode not in (0, 1):
        raise RuntimeError(f"prettier failed to run (exit {result.returncode})")
    count = 0
    if result.returncode == 1:
        # --check reports a human summary. Ask the same formatter for just the
        # differing paths so that formatting findings can be reconciled by file.
        differing = run([*command, "--list-different", "--", *paths])
        files = differing.stdout.splitlines()
        if (
            differing.returncode != 1
            or differing.stderr
            or not files
            or not set(files) <= set(paths)
        ):
            raise RuntimeError(
                "prettier check disagrees with its list of differing paths"
            )
        for filename in files:
            diagnostic(
                "prettier", filename, "unformatted", 1, "File would be reformatted"
            )
        count = len(files)
    print(f"prettier: {len(paths)} files, {count} findings")


def reconcile_baseline():
    entries = json.loads(Path("lint-baseline.json").read_text())
    if not isinstance(entries, list):
        raise TypeError("lint-baseline.json must contain a list of entries")
    today = datetime.now(timezone.utc).date()
    expected = Counter()
    failed = False
    for entry in entries:
        tool, filename, rule = (entry[field] for field in ("tool", "file", "rule"))
        key = (tool, filename, rule)
        count = entry["count"]
        expiry = date.fromisoformat(entry["expires"])
        if (
            tool not in {"ruff", "ruff-format", "shellcheck", "eslint", "prettier"}
            or not filename
            or Path(filename).is_absolute()
            or ".." in Path(filename).parts
            or not rule
            or type(count) is not int
            or count <= 0
            or not entry["reason"].strip()
            or not entry["issue"].strip()
            or expiry.isoformat() != entry["expires"]
            or key in expected
        ):
            raise ValueError(f"Invalid or duplicate baseline entry: {entry}")
        expected[key] = count
        if today > expiry:
            print(
                f"Expired baseline: {tool} {filename} {rule} ({expiry})",
                file=sys.stderr,
            )
            failed = True
    for key in sorted(findings.keys() | expected.keys()):
        actual, allowed = findings[key], expected[key]
        if actual > allowed:
            print(
                f"Unbaselined finding: {' '.join(key)} (found {actual}, baseline {allowed})",
                file=sys.stderr,
            )
            failed = True
        elif actual < allowed:
            print(
                f"Stale baseline: {' '.join(key)} (found {actual}, baseline {allowed})",
                file=sys.stderr,
            )
            failed = True
    print(
        f"Baseline: {len(expected)} entries, {sum(expected.values())} allowed findings"
    )
    return not failed


def main():
    # Use default rules and formatter options. Ignore inline suppressions.
    ruff = pinned_tool("ruff", "0.17.8", ["uvx", "ruff@0.17.8"])
    shellcheck = pinned_tool(
        "shellcheck",
        "0.12.0",
        ["uvx", "--from", "shellcheck-py==0.12.0.1", "shellcheck"],
    )
    eslint = pinned_tool("eslint", "v9.39.5")
    prettier = pinned_tool("prettier", "3.10.3")
    os.environ.pop("SHELLCHECK_OPTS", None)
    python, shell, javascript = tracked_sources()
    structured_check(
        "ruff",
        [
            *ruff,
            "check",
            "--config",
            "ruff.toml",
            "--ignore-noqa",
            "--output-format=json",
        ],
        python,
    )
    structured_check(
        "ruff-format",
        [*ruff, "format", "--check", "--config", "ruff.toml", "--output-format=json"],
        python,
    )
    structured_check("shellcheck", [*shellcheck, "--norc", "--format=json"], shell)
    structured_check(
        "eslint",
        [
            *eslint,
            "--config",
            "lint/eslint.config.mjs",
            "--no-inline-config",
            "--max-warnings=0",
            "--format=json",
        ],
        javascript,
    )
    check_prettier(
        [
            *prettier,
            "--ignore-path",
            ".prettierignore",
            "--no-config",
            "--no-editorconfig",
        ],
        javascript,
    )
    if reconcile_baseline():
        print("Standard linters: PASS")
        return 0
    print("Standard linters: FAIL", file=sys.stderr)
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
) as exc:
    print(f"Standard linters: FAIL: {exc}", file=sys.stderr)
    sys.exit(1)
PY
