import pytest

from app import pipeline_control


@pytest.fixture(autouse=True)
def sandbox_pipeline_settings(monkeypatch):
    """Existing write tests exercise the explicitly enabled configuration."""
    monkeypatch.setenv("PIPELINE_ENABLED", "true")
    monkeypatch.setattr(pipeline_control, "usage", pipeline_control.DailyUsage())
