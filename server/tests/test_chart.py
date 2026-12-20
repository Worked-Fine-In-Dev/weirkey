import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "charts" / "weirkey"
TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount"
PINNED = re.compile(r"^[^\s:@]+(:[\w.-]+)?@sha256:[0-9a-f]{64}$")

HELM = shutil.which("helm")
pytestmark = pytest.mark.skipif(HELM is None, reason="needs helm")


def render(*sets: str) -> dict[str, Any]:
    args = ["--set", "rbac.namespaces={apps}", "--set", "secrets.WEIRKEY_EVIDENCE_KEY=" + "k" * 32]
    for s in sets:
        args += ["--set", s]
    assert HELM
    out = subprocess.run(  # noqa: S603
        [HELM, "template", "weirkey", str(CHART), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    deployment: dict[str, Any] = next(d for d in docs if d["kind"] == "Deployment")
    return deployment["spec"]["template"]["spec"]


def containers(pod: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["name"]: c for c in pod["containers"]}


def token_volumes(pod: dict[str, Any]) -> set[str]:
    return {
        v["name"]
        for v in pod.get("volumes", [])
        if any("serviceAccountToken" in s for s in v.get("projected", {}).get("sources", []))
    }


def test_default_images_are_pinned_by_digest() -> None:
    for name, c in containers(render()).items():
        assert PINNED.match(c["image"]), f"{name} image {c['image']} has no digest"


def test_opa_gets_no_service_account_token() -> None:
    pod = render()
    assert pod["automountServiceAccountToken"] is False
    opa = containers(pod)["opa"]
    mounts = opa.get("volumeMounts", [])
    assert not [m for m in mounts if m["mountPath"].startswith(TOKEN_PATH)]
    assert not [m for m in mounts if m["name"] in token_volumes(pod)]


def test_api_keeps_its_service_account_token() -> None:
    pod = render()
    (volume,) = [v for v in pod["volumes"] if v["name"] in token_volumes(pod)]
    paths = {
        item["path"]
        for s in volume["projected"]["sources"]
        for item in (
            [s["serviceAccountToken"]]
            if "serviceAccountToken" in s
            else s.get("configMap", s.get("downwardAPI", {})).get("items", [])
        )
    }
    assert paths == {"token", "ca.crt", "namespace"}
    api = containers(pod)["api"]
    assert {"name": volume["name"], "mountPath": TOKEN_PATH, "readOnly": True} in api[
        "volumeMounts"
    ]


def test_digest_can_be_cleared_for_a_local_image() -> None:
    pod = render("image.repository=weirkey-server", "image.tag=smoke", "image.digest=")
    assert containers(pod)["api"]["image"] == "weirkey-server:smoke"


def test_compose_images_are_pinned_and_match_the_chart() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    images = {name: s["image"] for name, s in compose["services"].items() if "image" in s}
    for name, image in images.items():
        assert PINNED.match(image), f"docker-compose {name} image {image} has no digest"
    values = yaml.safe_load((CHART / "values.yaml").read_text())["opa"]["image"]
    assert images["opa"] == f"{values['repository']}:{values['tag']}@{values['digest']}"
