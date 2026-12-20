"""Exercise the real lint entry point against independently planted faults."""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LINT_FILES = {
    ".github/workflows/lint.yml",
    ".prettierignore",
    "lint-baseline.json",
    "lint/.gitignore",
    "lint/eslint.config.mjs",
    "lint/package-lock.json",
    "lint/package.json",
    "ruff.toml",
    "scripts/lint.sh",
    "tests/lint/test_lint_planted_faults.py",
}


@pytest.fixture
def lint_copy(tmp_path):
    # The existing process-test workflow does not install the linters.
    # The Standard linters job installs all dependencies and runs these tests.
    if any(
        not (ROOT / "lint" / "node_modules" / ".bin" / tool).is_file()
        for tool in ("eslint", "prettier")
    ):
        pytest.skip("Lint proof requires npm ci --prefix lint")
    if any(
        not shutil.which(tool) and not shutil.which("uvx")
        for tool in ("ruff", "shellcheck")
    ):
        pytest.skip("Lint proof requires the pinned native tools or uvx")

    listed = subprocess.check_output(["git", "ls-files", "--cached", "-z"], cwd=ROOT)
    files = set(os.fsdecode(listed).split("\0")) - {""}
    # Also include the new lint files during the developer's pre-commit proof.
    files.update(LINT_FILES)
    for filename in sorted(files):
        target = tmp_path / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / filename, target, follow_symlinks=False)
    (tmp_path / "lint" / "node_modules").symlink_to(
        ROOT / "lint" / "node_modules", target_is_directory=True
    )

    # Use a new index and object store; neither the real worktree nor its index
    # is changed. Clearing Git routing variables also isolates linked worktrees.
    env = os.environ.copy()
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        env.pop(name, None)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, env=env, check=True)
    subprocess.run(
        ["git", "update-index", "--add", "-z", "--stdin"],
        input=b"\0".join(os.fsencode(f) for f in sorted(files)) + b"\0",
        cwd=tmp_path,
        env=env,
        check=True,
    )
    return tmp_path, env


def run_lint(copy, case):
    root, env = copy
    started = time.monotonic()
    result = subprocess.run(
        [str(root / "scripts/lint.sh")],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    print(f"{case}: {time.monotonic() - started:.2f}s (exit {result.returncode})")
    return result.returncode, result.stdout + result.stderr


def test_clean_copy_passes(lint_copy):
    status, output = run_lint(lint_copy, "clean")
    assert status == 0, output
    assert "Standard linters: PASS" in output


@pytest.mark.parametrize(
    "case,filename,source,expected",
    [
        (
            "ruff-undefined",
            "lint-probe.py",
            "print(undefined_lint_probe)\n",
            "Unbaselined finding: ruff lint-probe.py F821",
        ),
        (
            "ruff-format",
            "lint-probe.py",
            "value=1\n",
            "Unbaselined finding: ruff-format lint-probe.py unformatted",
        ),
        (
            "shellcheck",
            "lint-probe.sh",
            '#!/usr/bin/env bash\nvalue="a b"\nprintf "%s\\n" $value\n',
            "Unbaselined finding: shellcheck lint-probe.sh SC2086",
        ),
        (
            "shellcheck-extensionless",
            "lint-probe",
            '#!/usr/bin/env -S bash -e\nvalue="a b"\nprintf "%s\\n" $value\n',
            "Unbaselined finding: shellcheck lint-probe SC2086",
        ),
        (
            "eslint",
            "lint-probe.mjs",
            "console.log(undefinedLintProbe);\n",
            "Unbaselined finding: eslint lint-probe.mjs no-undef",
        ),
        (
            "prettier",
            "lint-probe.mjs",
            "console.log( 1 );\n",
            "Unbaselined finding: prettier lint-probe.mjs unformatted",
        ),
    ],
)
def test_planted_fault_fails(lint_copy, case, filename, source, expected):
    root, env = lint_copy
    (root / filename).write_text(source)
    subprocess.run(
        ["git", "update-index", "--add", "--", filename], cwd=root, env=env, check=True
    )
    status, output = run_lint(lint_copy, case)
    assert status != 0, output
    assert expected in output, output
    assert "Standard linters: FAIL" in output


@pytest.mark.parametrize("case", ["expired", "stale"])
def test_baseline_fault_fails(lint_copy, case):
    root, _ = lint_copy
    path = root / "lint-baseline.json"
    entries = json.loads(path.read_text())
    if case == "expired" and entries:
        entries[0]["expires"] = "2000-01-01"
    else:
        entries.append(
            {
                "tool": "ruff",
                "file": "lint-probe-stale.py",
                "rule": "F821",
                "count": 1,
                "reason": "Planted stale finding",
                "issue": "ByronDarlison/ai-config#2556",
                "expires": "2000-01-01" if case == "expired" else "2027-03-31",
            }
        )
    expected = (
        "Expired baseline:"
        if case == "expired"
        else "Stale baseline: ruff lint-probe-stale.py F821"
    )
    path.write_text(json.dumps(entries))
    status, output = run_lint(lint_copy, case)
    assert status != 0, output
    assert expected in output, output
    assert "Standard linters: FAIL" in output
