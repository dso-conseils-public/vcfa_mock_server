import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.simulation_config import SimulationConfig, load_config


def test_default_config_has_expected_catalogs_and_valid_weights():
    config = load_config()
    assert [item.kind for item in config.catalogs].count("linux") == 3
    assert [item.kind for item in config.catalogs].count("windows") == 2
    assert [item.kind for item in config.catalogs].count("workflow") == 1
    assert all(len(item.day2) >= 2 for item in config.catalogs)


def test_invalid_distributions_and_effects_are_rejected():
    path = Path(__file__).parent.parent / "app" / "simulation.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["catalogs"][0]["create"] += 1
    with pytest.raises(ValidationError, match="create catalog weights"):
        SimulationConfig.model_validate(data)
    data["catalogs"][0]["create"] -= 1
    data["catalogs"][0]["day2"][0]["effect"] = "workflow_execute"
    with pytest.raises(ValidationError, match="incompatible"):
        SimulationConfig.model_validate(data)


def test_invalid_environment_override_is_rejected(monkeypatch):
    monkeypatch.setenv("MOCK_SIMULATION_ENABLED", "yes")
    with pytest.raises(ValueError, match="must be true or false"):
        load_config()
