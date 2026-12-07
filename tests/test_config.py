from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from crew.config.loader import crew_home, load_config
from crew.config.models import AgentConfig, AgentRole, CrewConfig


def test_defaults_load_from_bundled_yaml() -> None:
    cfg = load_config()
    assert cfg.auth == "subscription"
    assert cfg.agent(AgentRole.PLANNER).model == "opus"
    assert cfg.agent(AgentRole.OPERATOR).model == "haiku"
    assert cfg.agent(AgentRole.ENGINEER).model == "sonnet"
    assert cfg.scheduler.max_parallel_engineers == 1
    assert (crew_home() / "crew.config.yaml").is_file()


@pytest.mark.parametrize(
    "model", ["fable", "claude-fable-5-2", "claude-mythos-5-2", "opus[1m]", "sonnet[1m]"]
)
def test_models_that_bill_extra_are_rejected(model: str) -> None:
    with pytest.raises(ValidationError, match="not allowed"):
        AgentConfig(model=model)


@pytest.mark.parametrize("model", ["opus", "sonnet", "haiku", "claude-sonnet-5-5"])
def test_subscription_models_accepted(model: str) -> None:
    assert AgentConfig(model=model).model == model


def test_unknown_model_rejected() -> None:
    with pytest.raises(ValidationError, match="not recognized"):
        AgentConfig(model="gpt-5")


def test_workspace_override_merges(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "crew.config.yaml").write_text(
        "scheduler:\n  max_parallel_engineers: 2\nagents:\n  operator:\n    model: sonnet\n",
        encoding="utf-8",
    )
    cfg = load_config(ws)
    assert cfg.scheduler.max_parallel_engineers == 2
    assert cfg.scheduler.max_attempts == 3  # untouched keys keep global values
    assert cfg.agent(AgentRole.OPERATOR).model == "sonnet"
    assert cfg.agent(AgentRole.OPERATOR).review_effort == "medium"


def test_unknown_keys_rejected() -> None:
    with pytest.raises(ValidationError):
        CrewConfig.model_validate({"schedular": {}})


def test_api_key_auth_not_offered() -> None:
    with pytest.raises(ValidationError):
        CrewConfig.model_validate({"auth": "api_key"})


def test_usage_meter_shows_plan_not_money() -> None:
    import time

    from crew.usage import bar, crew_share, extra_usage, plan_status

    soon = time.time() + 3600
    assert plan_status(None) == ("no report yet", "unknown")
    text, level = plan_status({"status": "allowed", "limit_type": "five_hour", "resets_at": soon})
    assert level == "ok" and text.startswith("OK (5-hour window), resets ")
    text, level = plan_status(
        {"status": "allowed_warning", "limit_type": "seven_day", "utilization": 0.82}
    )
    assert (text, level) == ("82% of weekly limit", "warn")
    assert plan_status({}, quota_until=soon)[1] == "limit"
    assert extra_usage({"overage_status": "rejected"}) == "off"
    assert crew_share({"day_spent": 3, "day_cap": 30}) == 0.1
    assert bar(0.1) == "▰▱▱▱▱▱▱▱▱▱" and bar(0.001) == "▰▱▱▱▱▱▱▱▱▱"
    assert "$" not in text
