"""Exercise the real type-check entry point against independently planted faults."""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

try:
    import pytest
except ImportError:
    # unittest's discovery must work without pytest in the ordinary test job.
    if os.environ.get("TYPECHECK_PROOF_REQUIRED") == "1":
        raise
    import unittest

    raise unittest.SkipTest("Type-check proof requires pytest")

ROOT = Path(__file__).resolve().parents[1]
TYPECHECK_FILES = {
    "tsconfig.json",
    "typecheck-baseline.json",
    "scripts/typecheck.sh",
    "tests/test_typecheck_planted_faults.py",
    ".github/workflows/typecheck.yml",
    "docs/type-checker-choice.md",
}


@pytest.fixture
def typecheck_copy(tmp_path):
    # The Type check job requires the proof and installs its pinned dependencies.
    # Other test runs may skip the proof when the type checkers are unavailable.
    missing = []
    if not (ROOT / "node_modules" / ".bin" / "tsc").is_file():
        missing.append("TypeScript (install the pinned workflow dependencies)")
    if not shutil.which("mypy"):
        missing.append("mypy")
    if (ROOT / "lint/package-lock.json").is_file() and not (
        ROOT / "lint/node_modules/@eslint/js"
    ).is_dir():
        missing.append("lint configuration dependencies (run npm ci --prefix lint)")
    if missing:
        message = f"Type-check proof requires {', '.join(missing)}"
        if os.environ.get("TYPECHECK_PROOF_REQUIRED") == "1":
            pytest.fail(message)
        pytest.skip(message)

    listed = subprocess.check_output(["git", "ls-files", "--cached", "-z"], cwd=ROOT)
    files = set(os.fsdecode(listed).split("\0")) - {""}
    # Also include the new type-check files during the developer's pre-commit proof.
    files.update(TYPECHECK_FILES)
    for filename in sorted(files):
        target = tmp_path / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / filename, target, follow_symlinks=False)
    (tmp_path / "node_modules").symlink_to(
        ROOT / "node_modules", target_is_directory=True
    )

    if (ROOT / "lint/node_modules").is_dir():
        (tmp_path / "lint/node_modules").symlink_to(
            ROOT / "lint/node_modules", target_is_directory=True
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


def run_typecheck(copy, case):
    root, env = copy
    started = time.monotonic()
    result = subprocess.run(
        [str(root / "scripts/typecheck.sh")],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    print(f"{case}: {time.monotonic() - started:.2f}s (exit {result.returncode})")
    return result.returncode, result.stdout + result.stderr


def test_clean_copy_passes(typecheck_copy):
    status, output = run_typecheck(typecheck_copy, "clean")
    assert status == 0, output
    assert "Type check: PASS" in output


@pytest.mark.parametrize(
    "case,filename,source,expected",
    [
        (
            "mypy-argument-type",
            "typecheck-probe.py",
            'def takes_int(value: int) -> int:\n    return value\n\ntakes_int("wrong")\n',
            "Unbaselined error: mypy typecheck-probe.py arg-type",
        ),
        (
            "tsc-argument-count",
            "typecheck-probe.mjs",
            "function identity(value) { return value; }\nidentity(1, 2);\n",
            "Unbaselined error: tsc typecheck-probe.mjs TS2554",
        ),
        (
            "tsc-tsx-type",
            "typecheck-probe.tsx",
            'const value: number = "wrong";\nexport { value };\n',
            "Unbaselined error: tsc typecheck-probe.tsx TS2322",
        ),
    ],
)
def test_planted_fault_fails(typecheck_copy, case, filename, source, expected):
    root, env = typecheck_copy
    (root / filename).write_text(source)
    subprocess.run(
        ["git", "update-index", "--add", "--", filename], cwd=root, env=env, check=True
    )
    status, output = run_typecheck(typecheck_copy, case)
    assert status != 0, output
    assert expected in output, output
    assert "Type check: FAIL" in output


@pytest.mark.parametrize(
    "case",
    ["expired", "stale", "late-expiry", "invalid-issue", "foreign-issue", "duplicate"],
)
def test_baseline_fault_fails(typecheck_copy, case):
    root, env = typecheck_copy
    path = root / "typecheck-baseline.json"
    entries = json.loads(path.read_text())
    if not entries:
        filename = "typecheck-probe.py"
        source = 'def takes_int(value: int) -> int:\n    return value\n\ntakes_int("wrong")\n'
        tool, code = "mypy", "arg-type"
        (root / filename).write_text(source)
        subprocess.run(
            ["git", "update-index", "--add", "--", filename],
            cwd=root,
            env=env,
            check=True,
        )
        entries.append(
            {
                "tool": tool,
                "file": filename,
                "code": code,
                "count": 1,
                "reason": "Intentional type-check proof fault.",
                "issue": "ByronDarlison/call-coach#41",
                "expires": "2027-03-31",
            }
        )
    entry = entries[0]
    if case == "expired":
        entry["expires"] = "2000-01-01"
        expected = "Expired baseline:"
    elif case == "stale":
        entry["count"] += 1
        expected = f"Stale baseline: {entry['tool']} {entry['file']} {entry['code']}"
    else:
        if case == "late-expiry":
            entry["expires"] = "2027-04-01"
        elif case == "invalid-issue":
            entry["issue"] = "follow up later"
        elif case == "foreign-issue":
            entry["issue"] = "ByronDarlison/software-engine#774"
        else:
            entries.append(entry.copy())
        expected = "Invalid or duplicate baseline entry:"
    path.write_text(json.dumps(entries))
    status, output = run_typecheck(typecheck_copy, case)
    assert status != 0, output
    assert expected in output, output
    assert "Type check: FAIL" in output
