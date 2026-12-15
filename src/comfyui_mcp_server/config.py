"""Runtime configuration from the environment."""

from dataclasses import dataclass, field
import os
from pathlib import Path


def setting(name, default=None):
    return os.getenv("FRONT_DOOR_" + name, os.getenv("MFD_" + name, default))


@dataclass(frozen=True)
class Settings:
    registry: str | None = None
    tokens_file: str | None = None
    state_dir: Path | None = None
    host: str = "0.0.0.0"
    port: int = 8765
    gateway_url: str = ""
    gateway_key: str = field(default="", repr=False)
    gateway_model: str = ""
    output_retention_days: int = 14
    cap_per_token_per_box: int = 5
    cap_global: int = 50

    @staticmethod
    def registry_path():
        return os.environ.get("MFD_REGISTRY")

    @staticmethod
    def tokens_path():
        return setting("TOKENS_FILE")

    @staticmethod
    def state_path():
        return setting("STATE_DIR")

    @classmethod
    def from_env(cls):
        env = os.environ
        state = cls.state_path()
        settings = cls(
            registry=cls.registry_path(),
            tokens_file=cls.tokens_path(),
            state_dir=Path(state) if state else None,
            host=env.get("MFD_HOST", "0.0.0.0"),
            port=int(env.get("MFD_PORT", "8765")),
            gateway_url=env.get("GATEWAY_URL", ""),
            gateway_key=env.get("GATEWAY_KEY", ""),
            gateway_model=env.get("GATEWAY_MODEL", ""),
            output_retention_days=int(setting("OUTPUT_RETENTION_DAYS", "14")),
            cap_per_token_per_box=int(setting("CAP_PER_TOKEN_PER_BOX", "5")),
            cap_global=int(setting("CAP_GLOBAL", "50")),
        )
        if min(settings.output_retention_days, settings.cap_per_token_per_box, settings.cap_global) < 1:
            raise ValueError("Retention and queue limits must be positive")
        return settings
