from unittest.mock import patch

from parts_mcp.sentry import initialize_sentry


def test_initialize_sentry_without_dsn(monkeypatch):
    monkeypatch.delenv("SENTRY_DSN", raising=False)

    with patch("parts_mcp.sentry.sentry_sdk.init") as init:
        initialize_sentry()

    init.assert_not_called()


def test_initialize_sentry_with_dsn(monkeypatch):
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.com/1")
    monkeypatch.setenv("SENTRY_ENVIRONMENT", "production")
    monkeypatch.setenv("SENTRY_RELEASE", "parts-mcp@1.2.3")

    with (
        patch("parts_mcp.sentry.sentry_sdk.init") as init,
        patch("parts_mcp.sentry.sentry_sdk.set_tag") as set_tag,
    ):
        initialize_sentry()

    init.assert_called_once_with(
        dsn="https://public@example.com/1",
        environment="production",
        release="parts-mcp@1.2.3",
        traces_sample_rate=0.1,
    )
    set_tag.assert_called_once_with("service", "parts-mcp")
