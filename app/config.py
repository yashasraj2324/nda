"""Settings from the environment. A local `.env` is read unless deployed; real
environment variables win over it. Secrets are SecretStr and never printed."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Mapping

from pydantic import BaseModel, ConfigDict, Field, SecretStr

ROOT = Path(__file__).resolve().parent.parent
# Only for a local SQLite database, so a clean checkout starts. Refused elsewhere.
_DEV_SECRET = "dev-only-not-a-secret"


class ConfigError(RuntimeError):
    pass


class Settings(BaseModel):
    """Field name upper-cased is the environment variable."""

    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)

    tms_base_url: str = "https://d2fx6o52qv8n2b.cloudfront.net"
    tms_api_key: SecretStr | None = None
    database_url: str = "sqlite:///./local.db"
    app_secret_key: SecretStr | None = None
    cron_secret: SecretStr | None = None
    webhook_secret: SecretStr | None = None
    console_password: SecretStr | None = None
    public_base_url: str = ""
    enable_eval_hooks: bool = False

    # Telegram bot, the optional second channel. Off unless all three are set.
    telegram_bot_token: SecretStr | None = None
    telegram_bot_username: str = ""
    telegram_webhook_secret: SecretStr | None = None  # A-Z a-z 0-9 _ - only
    # Local runs only: lets `python -m app.channels.telegram` DELETE the bot's webhook
    # before polling. The web app itself never polls.
    telegram_polling: bool = False

    # LLM layer: rules first, then the decision model, then the chat model.
    nvidia_api_key: SecretStr | None = None
    nvidia_base_url: str = "https://integrate.api.nvidia.com/v1"
    nvidia_model: str = "thinkingmachines/inkling-2-mini"
    nvidia_decision_model: str = "nvidia/nemotron-3.5-decision-8b"  # POST {base}/systemone
    llm_timeout_s: float = Field(default=8.0, gt=0)
    decision_timeout_s: float = Field(default=3.0, gt=0)

    request_deadline_s: int = Field(default=240, gt=0)
    tick_budget_s: int = Field(default=25, gt=0)
    tick_interval_s: int = Field(default=0, ge=0)  # in-process scheduler; 0 = off
    reminder_after_minutes: int = Field(default=120, gt=0)  # no reply -> one reminder
    handoff_after_minutes: int = Field(default=120, gt=0)  # after the reminder -> ops
    send_window_start_hour: int = Field(default=9, ge=0, le=23)  # IST, business-initiated only
    send_window_end_hour: int = Field(default=21, ge=1, le=24)
    auto_contact: bool = True
    contact_batch: int = Field(default=5, ge=0)
    ops_contact: str = ""  # shown to angry customers; never invent a number
    log_level: str = "INFO"

    deployed: bool = False  # running from our Docker image

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_bot_username
                    and self.telegram_webhook_secret)

    def secrets(self) -> list[str]:
        """Values the log handler must never print."""
        values = [v.get_secret_value() for _, v in self if isinstance(v, SecretStr)]
        if self.database_url.startswith("postgres"):
            values.append(self.database_url)
        if self.telegram_bot_token:
            # Also the part after the colon: it survives if the number before it is masked.
            values.append(self.telegram_bot_token.get_secret_value().partition(":")[2])
        return [v for v in values if len(v) >= 6]


def read_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip().removeprefix("export ")
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        values[key.strip()] = value
    return values


def load_settings(environ: Mapping[str, str] | None = None,
                  env_file: Path | None = ROOT / ".env") -> Settings:
    environ = os.environ if environ is None else environ
    deployed = bool(environ.get("FLY_APP_NAME") or environ.get("REQUIRE_SECRETS"))
    merged = {} if deployed or env_file is None else read_env_file(env_file)
    merged.update(environ)
    # An empty value means "not set".
    data = {name: merged[name.upper()] for name in Settings.model_fields
            if merged.get(name.upper(), "").strip()}
    data["deployed"] = deployed
    settings = Settings.model_validate(data)

    local_sqlite = settings.database_url.startswith("sqlite:")
    # sqlite:////data/app.db is absolute; a relative path is lost with the container.
    if deployed and local_sqlite and not settings.database_url.startswith("sqlite:////"):
        raise ConfigError("DATABASE_URL must be an absolute path on the persistent disk, "
                          "for example sqlite:////data/app.db")
    if settings.app_secret_key is None:
        if deployed or not local_sqlite:
            raise ConfigError("APP_SECRET_KEY is required for a deployment")
        logging.getLogger("app.config").warning(
            "APP_SECRET_KEY unset: using a development key (local only)")
        settings.app_secret_key = SecretStr(_DEV_SECRET)
    return settings
