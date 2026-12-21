"""Release builds take every build-time tool from a version and hash pin."""

import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
CONSTRAINTS = "--build-constraints build-constraints.txt --require-hashes"


def _workflow(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load((WORKFLOWS / name).read_text())
    return loaded


def _steps(workflow: str, job: str) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = _workflow(workflow)["jobs"][job]["steps"]
    return steps


def _step(steps: list[dict[str, Any]], action: str) -> dict[str, Any]:
    return next(s for s in steps if str(s.get("uses", "")).startswith(action + "@"))


def _stage_images(dockerfile: Path) -> dict[str, str]:
    stages = re.findall(r"^FROM\s+(\S+)\s+AS\s+(\S+)$", dockerfile.read_text(), re.MULTILINE)
    return {stage: image for image, stage in stages}


def _uv_build_lines(text: str) -> list[str]:
    return [
        line for line in text.replace("\\\n", " ").splitlines() if re.search(r"\buv build\b", line)
    ]


@pytest.mark.parametrize(
    ("workflow", "job"), [("release.yml", "build"), ("test-release.yml", "build")]
)
def test_publishing_builds_use_the_pinned_uv(workflow: str, job: str) -> None:
    steps = _steps(workflow, job)
    assert not [s for s in steps if str(s.get("uses", "")).startswith("astral-sh/setup-uv@")]
    assert any("scripts/install-uv.sh" in s.get("run", "") for s in steps)
    assert _stage_images(ROOT / "server" / "Dockerfile")["uv"].count("@sha256:") == 1


@pytest.mark.parametrize(
    "path", ["release.yml", "test-release.yml", "ci.yml", "../../server/Dockerfile"]
)
def test_every_uv_build_takes_the_backend_from_hashed_constraints(path: str) -> None:
    lines = _uv_build_lines((WORKFLOWS / path).read_text())
    assert lines
    for line in lines:
        assert CONSTRAINTS in re.sub(r"\s+", " ", line), line


def test_image_build_never_builds_workspace_packages_with_uv_sync() -> None:
    syncs = [
        line
        for line in (ROOT / "server" / "Dockerfile").read_text().splitlines()
        if "uv sync" in line
    ]
    assert syncs
    assert all("--no-install-workspace" in line for line in syncs)


def test_build_constraints_pin_every_backend_by_hash() -> None:
    text = (ROOT / "build-constraints.txt").read_text().replace("\\\n", " ")
    pins = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(
            r"([A-Za-z0-9._-]+)==(\S+)((?:\s+--hash=sha256:[0-9a-f]{64})+)\s*", line
        )
        assert match, line
        pins[match[1].lower()] = match[2]
    for package in ("server", "sdk-python"):
        build = tomllib.loads((ROOT / package / "pyproject.toml").read_text())["build-system"]
        for requirement in build["requires"]:
            assert re.split(r"[<>=!~\[; ]", requirement)[0].lower() in pins


def test_qemu_and_buildkit_images_are_pinned_by_digest() -> None:
    images = _stage_images(ROOT / ".github" / "build-images" / "Dockerfile")
    assert set(images) == {"binfmt", "buildkit"}
    assert all("@sha256:" in image for image in images.values())

    steps = _steps("release.yml", "image-and-chart")
    qemu = _step(steps, "docker/setup-qemu-action")["with"]
    assert qemu["image"] == "${{ steps.build-images.outputs.binfmt }}"
    assert qemu["cache-image"] is False
    buildx = _step(steps, "docker/setup-buildx-action")["with"]
    assert buildx["driver-opts"] == "image=${{ steps.build-images.outputs.buildkit }}"
    reader = next(s for s in steps if s.get("id") == "build-images")
    assert ".github/build-images/Dockerfile" in reader["run"]
    assert "@sha256:" in reader["run"]


def test_dependabot_updates_the_pins() -> None:
    config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text())
    by_ecosystem: dict[str, list[str]] = {}
    for update in config["updates"]:
        dirs = update.get("directories") or [update["directory"]]
        by_ecosystem.setdefault(update["package-ecosystem"], []).extend(dirs)
        assert update["cooldown"]["default-days"] >= 7
    assert {"/server", "/.github/build-images"} <= set(by_ecosystem["docker"])
    assert "/" in by_ecosystem["uv"]
    assert (ROOT / "build-constraints.in").is_file()
