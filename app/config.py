from dataclasses import dataclass
import os
from urllib.parse import urlsplit
from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    """Application settings loaded from environment variables."""

    database_url: str
    primary_api_key: str
    fallback_api_key: str
    admin_secret: str


def load_settings() -> Settings:
    """Load configuration from environment variables without hardcoded secrets."""
    return Settings(
        database_url=os.getenv("DATABASE_URL", ""),
        primary_api_key=os.getenv("PRIMARY_API_KEY", ""),
        fallback_api_key=os.getenv("FALLBACK_API_KEY", ""),
        admin_secret=os.getenv("ADMIN_SECRET", ""),
    )


settings = load_settings()


def redact_secrets(text: str) -> str:
    """Mask configured secrets and database password if present in logs or errors."""
    redacted = text
    candidates = [
        settings.primary_api_key,
        settings.fallback_api_key,
        settings.admin_secret,
        settings.database_url,
    ]
    if settings.database_url:
        parsed = urlsplit(settings.database_url)
        if parsed.password:
            candidates.append(parsed.password)
    for secret in candidates:
        if secret:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted
