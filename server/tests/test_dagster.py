"""Dagster assets that ask Weirkey for access, materialized against a real server. Dagster pins
watchdog<7, which Google ADK can't use, so CI runs it in its own environment."""

from typing import Any

import dagster
import pytest
from fastapi.testclient import TestClient

from weirkey.dagster import request_access

from .test_cli import FixedPolicy
from .test_pipeline_step import as_dev, scale

__all__ = ["as_dev"]


def assets(staging: dict[str, Any], **extra: Any) -> list[dagster.AssetsDefinition]:
    trained: list[str] = []

    @dagster.asset
    def gpu_access() -> dict[str, Any]:
        return request_access("scale web", **scale(staging, **extra))

    @dagster.asset(deps=[gpu_access])
    def model() -> None:
        trained.append("model")

    model.trained = trained  # type: ignore[attr-defined]
    return [gpu_access, model]


def test_approved_access_lets_the_next_asset_run(  # type: ignore[no-untyped-def]
    app, as_dev: None, staging: dict[str, Any], client: TestClient
) -> None:
    app.state.policy = FixedPolicy("allow")
    defs = assets(staging)
    result = dagster.materialize(defs)
    shown = result.output_for_node("gpu_access")
    assert set(shown) == {"id", "status", "system_id", "scope", "policy"}
    assert client.get(f"/v1/requests/{shown['id']}").json()["status"] == "approved"
    assert defs[1].trained == ["model"]  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("decision", "extra", "status"),
    [("deny", {}, "denied"), ("require_approval", {"timeout": 0}, "cancelled")],
)
def test_no_access_fails_the_run_without_retries(  # type: ignore[no-untyped-def]
    app,
    as_dev: None,
    staging: dict[str, Any],
    client: TestClient,
    decision: str,
    extra: dict[str, Any],
    status: str,
) -> None:
    app.state.policy = FixedPolicy(decision)
    defs = assets(staging, **extra)
    result = dagster.materialize(defs, raise_on_error=False)
    assert not result.success
    (failure,) = [e for e in result.all_events if e.is_step_failure]
    error = failure.step_failure_data.user_failure_data
    assert error is not None and f"is {status}, not approved" in (error.description or "")
    assert failure.step_failure_data.error.cls_name == "Failure"  # type: ignore[union-attr]
    assert defs[1].trained == []  # type: ignore[attr-defined]
    (req,) = client.get("/v1/requests").json()
    assert req["status"] == status


def test_example_asks_even_when_only_the_model_is_materialized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import runpy
    from pathlib import Path

    asked: list[str] = []

    def fake(text: str, **kwargs: Any) -> dict[str, Any]:
        asked.append(text)
        return {"id": "r1", "status": "completed"}

    monkeypatch.setattr("weirkey.dagster.request_access", fake)
    example = Path(__file__).parents[2] / "examples" / "dagster" / "definitions.py"
    defs = runpy.run_path(str(example))["defs"]
    model = defs.resolve_assets_def("model")
    assert dagster.materialize([model], selection=["model"]).success
    assert len(asked) == 1
