from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    tg_bot_token: str = ""
    tg_proxy_url: str = ""
    e2e_telegram_chat_id: int | None = None
    yandex_api_key: str = ""
    yandex_folder_id: str = ""
    llm_api_key: str = ""
    llm_base_url: str = "https://ai.api.cloud.yandex.net/v1"
    # Alice AI LLM is also the model used for the catalog classifier and is the
    # default for the conversational and OCR flows.
    llm_model: str = "aliceai-llm"
    llm_timeout_seconds: float = Field(default=60, gt=0, le=600)
    system_prompt_google_doc_url: str = ""

    # Remote archive. Empty folder id keeps everything local, which is the default and
    # the safe state: the archive holds passport scans and signed contracts.
    google_drive_folder_id: str = ""
    google_service_account_file: Path = Path("runtime/secrets/service-account.json")
    drive_mirror_interval_seconds: float = Field(default=30, gt=0, le=3600)

    database_path: Path = Path("runtime/catering.sqlite3")
    output_dir: Path = Path("runtime/output")
    dialog_log_dir: Path = Path("runtime/dialogs")
    # The admin reads an archive containing passports and contracts.  It is deliberately
    # loopback-only by default and refuses to start without a password.
    admin_host: str = "127.0.0.1"
    admin_port: int = Field(default=8800, ge=1, le=65535)
    admin_password: str = ""
    v2_api_url: str = Field(default="http://127.0.0.1:8900", alias="V2_API_URL")
    menu_csv_path: Path = Path("data/configProject_Sheet1.csv")
    menu_tags_path: Path = Path("data/menu_tags.json")
    menu_tag_overrides_path: Path = Path("data/menu_tag_overrides.json")
    # Catalog groups the automatic composition must not propose on its own.
    menu_exclusions_path: Path = Path("data/menu_exclusions.json")
    menu_image_dir: Path = Path("data/kp/dishes")
    fallback_prompt_path: Path = Path("prompts/system.txt")
    contract_template_path: Path = Path("data/doc/LSC.html")
    contract_signature_path: str = ""
    contract_stamp_path: str = ""
    commission_percent: float = Field(default=10, ge=0, le=100)

    @property
    def model_id(self) -> str:
        if self.llm_model.startswith("gpt://"):
            return self.llm_model
        if "yandex" not in self.llm_base_url or not self.yandex_folder_id:
            return self.llm_model
        return f"gpt://{self.yandex_folder_id}/{self.llm_model}/latest"

    @property
    def drive_mirror_enabled(self) -> bool:
        """Both halves are required: a folder to write into and a key to write with."""
        return bool(
            self.google_drive_folder_id.strip()
            and self.google_service_account_file.is_file()
        )

    @property
    def effective_llm_api_key(self) -> str:
        return self.llm_api_key or self.yandex_api_key

    @property
    def effective_tg_proxy_url(self) -> str | None:
        value = self.tg_proxy_url.strip()
        if not value:
            return None
        return value if "://" in value else f"http://{value}"

    @model_validator(mode="after")
    def create_runtime_directories(self) -> Settings:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.dialog_log_dir.mkdir(parents=True, exist_ok=True)
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
