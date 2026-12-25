import logging
import os

import sentry_sdk

logger = logging.getLogger(__name__)


def initialize_sentry() -> None:
    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if not dsn:
        return

    environment = os.environ.get("SENTRY_ENVIRONMENT") or os.environ.get("ENVIRONMENT", "development")
    try:
        sentry_sdk.init(
            dsn=dsn,
            environment=environment,
            release=os.environ.get("SENTRY_RELEASE"),
            traces_sample_rate=0.1 if environment == "production" else 1.0,
        )
        sentry_sdk.set_tag("service", "parts-mcp")
    except Exception as exc:
        logger.warning("Failed to initialize Sentry: %s", exc)
