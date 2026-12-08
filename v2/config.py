"""Configuration of the v2 stack.

The `.env` of v1 is reused; every key added by v2 carries the `V2_` prefix so the two
versions can run side by side against different databases (see 03-architecture.md, 7).
"""

from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_path: Path = Field(default=Path("runtime/v2.sqlite3"), alias="V2_DATABASE_PATH")
    api_host: str = Field(default="127.0.0.1", alias="V2_API_HOST")
    api_port: int = Field(default=8900, alias="V2_API_PORT")
    web_origin: str = Field(default="http://127.0.0.1:5173", alias="V2_WEB_ORIGIN")
    bot_token: str = Field(default="", alias="V2_BOT_TOKEN")
    bot_api_url: str = Field(default="http://127.0.0.1:8900", alias="V2_BOT_API_URL")
    bot_web_url: str = Field(default="http://127.0.0.1:5173", alias="V2_BOT_WEB_URL")
    bot_state_path: Path = Field(
        default=Path("runtime/v2_bot_state.sqlite3"), alias="V2_BOT_STATE_PATH"
    )
    #: Shared with v1: Telegram is not reachable directly from the Russian server.
    tg_proxy_url: str = Field(default="", alias="TG_PROXY_URL")
    #: Shared with v1: PNG signature and stamp for the contract (empty — a placeholder).
    contract_signature_path: str = Field(default="", alias="CONTRACT_SIGNATURE_PATH")
    contract_stamp_path: str = Field(default="", alias="CONTRACT_STAMP_PATH")
    #: Publication (docs/v2/10-deploy.md): Mini App signature + allow list, bot by token.
    auth_required: bool = Field(default=False, alias="V2_AUTH_REQUIRED")
    allowed_tg_ids: str = Field(default="", alias="V2_ALLOWED_TG_IDS")
    service_token: str = Field(default="", alias="V2_SERVICE_TOKEN")
    init_data_max_age: int = Field(default=7 * 24 * 3600, alias="V2_INIT_DATA_MAX_AGE")
    #: Apply proposals from text/voice at once, without the «Применить» button.
    bot_auto_apply: bool = Field(default=True, alias="V2_BOT_AUTO_APPLY")
    llm_api_key: str = Field(default="", alias="LLM_API_KEY")
    yandex_api_key: str = Field(default="", alias="YANDEX_API_KEY")
    yandex_folder_id: str = Field(default="", alias="YANDEX_FOLDER_ID")
    llm_base_url: str = Field(default="https://ai.api.cloud.yandex.net/v1", alias="LLM_BASE_URL")
    llm_model: str = Field(default="aliceai-llm", alias="LLM_MODEL")
    #: Passport photos: aliceai-llm answers any image with HTTP 500 (checked 2026-09-24),
    #: qwen3.6-35b-a3b — the v1 default before 16.09 — reads them.
    llm_vision_model: str = Field(default="qwen3.6-35b-a3b", alias="LLM_VISION_MODEL")
    llm_timeout_seconds: float = Field(default=60, alias="LLM_TIMEOUT_SECONDS")

    # Shared with v1: the catalog and the stop list are one source for both versions.
    menu_csv_path: Path = Field(default=Path("data/configProject_Sheet1.csv"), alias="MENU_CSV_PATH")
    menu_exclusions_path: Path = Field(
        default=Path("data/menu_exclusions.json"), alias="MENU_EXCLUSIONS_PATH"
    )

    def absolute(self, value: Path) -> Path:
        return value if value.is_absolute() else ROOT / value

    @property
    def allowed_ids(self) -> set[int]:
        return {int(value) for value in self.allowed_tg_ids.replace(";", ",").split(",")
                if value.strip().isdigit()}

    @property
    def effective_llm_api_key(self) -> str:
        return self.llm_api_key or self.yandex_api_key

    @property
    def model_id(self) -> str:
        if self.llm_model.startswith("gpt://"):
            return self.llm_model
        if "yandex" in self.llm_base_url and self.yandex_folder_id:
            return f"gpt://{self.yandex_folder_id}/{self.llm_model}/latest"
        return self.llm_model


def load_settings() -> Settings:
    return Settings()
