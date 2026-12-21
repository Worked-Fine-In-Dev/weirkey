import hashlib
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "server-requirements.sh"
INSTALL_DOCS = [ROOT / "README.md", ROOT / "server" / "README.md", *(ROOT / "docs").rglob("*.md")]
PINNED = re.compile(
    r"([A-Za-z0-9_.\-]+)(\[[^\]]+\])?==(\S+)( ; [^-]+)?( --hash=sha256:[0-9a-f]{64})+"
)
UNLOCKED_INSTALL = re.compile(r"uvx weirkey-server|pip install (-U )?weirkey-server")


def _requirements(text: str) -> list[str]:
    joined = re.sub(r"\s*\\\n\s*", " ", text)
    return [line for line in joined.splitlines() if line.strip() and not line.startswith(" ")]


@pytest.mark.skipif(shutil.which("uv") is None or shutil.which("bash") is None, reason="needs uv")
def test_release_requirements_pin_and_hash_every_package(tmp_path: Path) -> None:
    server = tomllib.loads((ROOT / "server" / "pyproject.toml").read_text())["project"]
    version = server["version"]
    wheel = tmp_path / f"weirkey_server-{version}-py3-none-any.whl"
    wheel.write_bytes(b"built wheel")
    out = tmp_path / "weirkey-server-requirements.txt"

    subprocess.run(["bash", str(SCRIPT), str(tmp_path), str(out)], check=True, cwd=tmp_path)  # noqa: S603, S607

    lines = _requirements(out.read_text())
    assert lines[0] == (
        f"weirkey-server=={version} --hash=sha256:{hashlib.sha256(b'built wheel').hexdigest()}"
    )
    pinned = {}
    for line in lines:
        match = PINNED.fullmatch(line)
        assert match, f"not pinned to one version with hashes: {line}"
        pinned[match[1].lower().replace("_", "-")] = match[3]
    for dependency in server["dependencies"]:
        assert re.split(r"[\[<>=]", dependency)[0] in pinned


def test_release_requirements_need_a_built_server(tmp_path: Path) -> None:
    if shutil.which("uv") is None:
        pytest.skip("needs uv")
    result = subprocess.run(  # noqa: S603
        ["bash", str(SCRIPT), str(tmp_path), str(tmp_path / "out.txt")],  # noqa: S607
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert not (tmp_path / "out.txt").exists()


def test_docs_install_the_server_with_hashes() -> None:
    for doc in INSTALL_DOCS:
        for number, line in enumerate(doc.read_text().splitlines(), 1):
            assert not UNLOCKED_INSTALL.search(line), f"{doc.relative_to(ROOT)}:{number}: {line}"
    install = (ROOT / "docs" / "deploy" / "install.md").read_text()
    assert "pip install --require-hashes --no-deps -r weirkey-server-requirements.txt" in install


def _shell_commands(doc: Path) -> list[str]:
    blocks = re.findall(r"```bash\n(.*?)```", doc.read_text(), re.DOTALL)
    return [line for block in blocks for line in re.sub(r"\s*\\\n\s*", " ", block).splitlines()]


def test_docs_check_the_requirements_file_came_from_the_release_tag() -> None:
    release_version = re.search(r"^WEIRKEY_VERSION=(\S+)$", (ROOT / "README.md").read_text(), re.M)
    assert release_version, "README.md: no WEIRKEY_VERSION= line for the release check to read"
    verify = (
        "gh attestation verify weirkey-server-requirements.txt --repo Worked-Fine-In-Dev/weirkey"
        " --signer-workflow Worked-Fine-In-Dev/weirkey/.github/workflows/release.yml"
        ' --source-ref "refs/tags/v$WEIRKEY_VERSION" && '
    )
    installing = [d for d in INSTALL_DOCS if "-r weirkey-server-requirements.txt" in d.read_text()]
    assert len(installing) >= 4
    for doc in installing:
        name = doc.relative_to(ROOT)
        assert "releases/latest/" not in doc.read_text(), name
        commands = _shell_commands(doc)
        assert f"WEIRKEY_VERSION={release_version[1]}" in commands, name
        download = (
            "curl -fsSLO https://github.com/Worked-Fine-In-Dev/weirkey/releases/download/"
            "v$WEIRKEY_VERSION/weirkey-server-requirements.txt"
        )
        assert any(command.startswith(download) for command in commands), name
        for command in commands:
            if "-r weirkey-server-requirements.txt" in command:
                checked, _, install = command.partition(verify)
                assert install and not checked, f"{name}: install before the check: {command}"
                assert "--require-hashes" in install, f"{name}: {command}"


def test_releases_publish_the_requirements_file_with_the_release() -> None:
    release = (ROOT / ".github" / "workflows" / "release.yml").read_text()
    assert "scripts/server-requirements.sh" in release
    joined = re.sub(r"\s*\\\n\s*", " ", release)
    assert re.search(
        r'gh release create "\$GITHUB_REF_NAME" requirements/weirkey-server-requirements\.txt ',
        joined,
    )
    assert "gh release upload" not in release
    assert "--clobber" not in release
    assert "grep -m1 '^WEIRKEY_VERSION=' README.md" in release


def test_nothing_publishes_unless_release_page_claimed_the_tag() -> None:
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "release.yml").read_text())["jobs"]
    publishing = [name for name, job in jobs.items() if "environment" in job]
    assert publishing

    def needs(job: str) -> list[str]:
        found = jobs[job].get("needs", [])
        return [found] if isinstance(found, str) else list(found)

    for name in publishing:
        pending, upstream = needs(name), set()
        while pending:
            job = pending.pop()
            upstream.add(job)
            pending.extend(needs(job))
        assert "release-page" in upstream, name
