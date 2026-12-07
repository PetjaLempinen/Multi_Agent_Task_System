"""Locate crew's home directory and load layered configuration."""

from __future__ import annotations

import os
import shutil
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from crew.config.models import CrewConfig

CONFIG_NAME = "crew.config.yaml"


def crew_home() -> Path:
    """~/.crew, or $CREW_HOME (used by tests to isolate state)."""
    home = Path(os.environ.get("CREW_HOME", "~/.crew")).expanduser()
    home.mkdir(parents=True, exist_ok=True)
    (home / "logs").mkdir(exist_ok=True)
    return home


def _bundled_default() -> Path | None:
    # Installed wheel ships the default as crew/_default_config.yaml; an editable
    # install reads it from the repository root.
    try:
        res = resources.files("crew").joinpath("_default_config.yaml")
        if res.is_file():
            return Path(str(res))
    except (ModuleNotFoundError, FileNotFoundError):
        pass
    repo = Path(__file__).resolve().parents[2] / CONFIG_NAME
    return repo if repo.is_file() else None


def _deep_merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _read_yaml(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: top level must be a mapping")
    return data


def ensure_global_config() -> Path:
    path = crew_home() / CONFIG_NAME
    if not path.exists():
        src = _bundled_default()
        if src is not None:
            shutil.copyfile(src, path)
        else:
            path.write_text("auth: subscription\n", encoding="utf-8")
    return path


def load_config(workspace: Path | None = None) -> CrewConfig:
    """Global config, overlaid by `<workspace>/crew.config.yaml` when present."""
    data = _read_yaml(ensure_global_config())
    if workspace is not None:
        local = workspace / CONFIG_NAME
        if local.is_file():
            data = _deep_merge(data, _read_yaml(local))
    return CrewConfig.model_validate(data)
