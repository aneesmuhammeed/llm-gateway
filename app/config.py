from dataclasses import dataclass
import os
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
