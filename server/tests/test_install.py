import hashlib
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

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


def test_releases_publish_the_requirements_file() -> None:
    release = (ROOT / ".github" / "workflows" / "release.yml").read_text()
    assert "scripts/server-requirements.sh" in release
    assert "gh release upload" in release
