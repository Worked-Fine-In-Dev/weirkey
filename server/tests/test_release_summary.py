import os
import re
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github/scripts/release-changes.sh"
OPENING = re.compile(r"^ {0,3}(~{3,}|`{3,})")


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _release(repo: Path, before: dict[str, str], after: dict[str, str]) -> str:
    _git(repo, "init", "-q", "-b", "main")
    for files, message in ((before, "first"), (after, "second")):
        for name, text in files.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "--allow-empty", "-m", message)
        if message == "first":
            _git(repo, "tag", "v0.1.0")
    sha = _git(repo, "rev-parse", "HEAD").strip()
    result = subprocess.run(  # noqa: S603
        [str(SCRIPT)],
        cwd=repo,
        env={**os.environ, "GITHUB_SHA": sha, "GITHUB_REPOSITORY": "o/r"},
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def _blocks(markdown: str) -> list[tuple[str, str]]:
    """(info string, content) of each fenced block, closed as CommonMark closes them."""
    blocks: list[tuple[str, str]] = []
    lines = iter(markdown.splitlines(keepends=True))
    for line in lines:
        opening = OPENING.match(line)
        if not opening:
            continue
        fence = opening.group(1)
        closing = re.compile(rf"^ {{0,3}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*$")
        content = ""
        for inner in lines:
            if closing.match(inner.rstrip("\n")):
                break
            content += inner
        else:
            raise AssertionError("fence never closed")
        blocks.append((line[len(fence) :].strip(), content))
    return blocks


def test_a_line_of_tildes_in_the_diff_cannot_close_the_fence(tmp_path: Path) -> None:
    text = "intro\n~~~\n~~~~~~~~\n```\nafter\n"
    out = _release(
        tmp_path,
        {".github/notes.md": text},
        {".github/notes.md": text.replace("after", "changed")},
    )
    full = _git(tmp_path, "diff", "v0.1.0", "HEAD", "--", ".github", "actions")
    assert " ~~~~~~~~\n" in full
    blocks = _blocks(out)
    assert [info for info, _ in blocks] == ["text", "diff"]
    assert ".github/notes.md" in blocks[0][1]
    assert blocks[1][1] == full
    assert out.rstrip("\n").splitlines()[-1] == "~" * 9


def test_a_cut_diff_warns_and_still_lists_every_file(tmp_path: Path) -> None:
    padding = "".join(f"harmless line {i}\n" for i in range(20000))
    out = _release(
        tmp_path,
        {"actions/gate/gate.sh": "echo ok\n"},
        {".github/aaa.txt": padding, "actions/gate/gate.sh": "echo tampered\n"},
    )
    full = _git(tmp_path, "diff", "v0.1.0", "HEAD", "--", ".github", "actions")
    assert len(full.encode()) > 200000
    stat, diff = (content for _, content in _blocks(out))
    assert ".github/aaa.txt" in stat and "actions/gate/gate.sh" in stat
    assert "2 files changed" in stat
    assert "tampered" not in diff
    assert full.startswith(diff) and diff.endswith("\n") and len(diff.encode()) <= 200000
    warning = f"the diff below is cut at 200000 of {len(full.encode())} bytes"
    assert out.count(warning) == 2
    assert "[full diff](https://github.com/o/r/compare/v0.1.0..." in out


def test_a_small_diff_is_shown_whole_without_a_warning(tmp_path: Path) -> None:
    out = _release(
        tmp_path,
        {".github/workflows/ci.yml": "on: push\n"},
        {".github/workflows/ci.yml": "on: [push, pull_request]\n"},
    )
    full = _git(tmp_path, "diff", "v0.1.0", "HEAD", "--", ".github", "actions")
    assert [content for _, content in _blocks(out)][1] == full
    assert "Warning" not in out


def test_no_workflow_changes_say_none(tmp_path: Path) -> None:
    out = _release(tmp_path, {"README.md": "a\n"}, {"README.md": "b\n"})
    assert out.rstrip("\n").endswith("None.")


def test_the_release_workflow_writes_the_summary_with_the_script() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
    steps = workflow["jobs"]["check"]["steps"]
    step = next(s for s in steps if s.get("name") == "Changes since the last release")
    assert step["run"].strip() == '.github/scripts/release-changes.sh >> "$GITHUB_STEP_SUMMARY"'
