from functools import lru_cache

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Every tunable in the system lives here. Nothing else reads env vars."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- app ---
    log_level: str = "INFO"
    max_request_bytes: int = 26 * 1024 * 1024

    # --- database ---
    database_url: str = "postgresql+asyncpg://interniq:interniq@localhost:5432/interniq"
    db_pool_size: int = 5
    db_statement_timeout_ms: int = 15_000

    # --- auth ---
    jwt_secret: SecretStr = SecretStr("")
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 15
    refresh_token_days: int = 7
    login_rate_limit_attempts: int = 5
    login_rate_limit_window_seconds: int = 300

    # --- uploads ---
    max_upload_bytes: int = 5 * 1024 * 1024
    max_pdf_pages: int = 6
    max_files_per_upload: int = 20
    min_text_chars: int = 200

    # --- LLM ---
    gemini_api_key: SecretStr = SecretStr("")
    gemini_model: str = "gemini-3.5-flash-lite"  # gemini-2.5-flash is closed to new API keys
    gemini_base_url: str = ""  # empty = Google's default endpoint; set for a proxy or a local test stub
    llm_temperature: float = Field(default=0.1, ge=0.0, le=0.2)
    llm_thinking_budget: int = -1  # -1 = model default; >= 0 sets an explicit budget
    llm_timeout_seconds: float = 60.0
    llm_max_retries: int = 3
    llm_backoff_base_seconds: float = 1.0
    llm_backoff_max_seconds: float = 20.0
    llm_validation_retries: int = 1
    llm_max_input_tokens: int = 12_000
    llm_chars_per_token: float = 4.0
    llm_price_input_per_mtok: float = 0.30
    llm_price_output_per_mtok: float = 2.50
    breaker_failure_threshold: int = 5
    breaker_cooldown_seconds: float = 60.0

    # --- scoring (weights must sum to 1) ---
    weight_must_have: float = 0.50
    weight_nice_to_have: float = 0.15
    weight_experience: float = 0.15
    weight_projects: float = 0.15
    weight_education: float = 0.05
    credit_evidenced: float = 1.0
    credit_claimed_only: float = 0.3
    min_questions: int = 5
    max_questions: int = 8

    # --- worker / queue ---
    embedded_worker: bool = False  # run the worker inside the API process (single free-tier service)
    worker_concurrency: int = 2
    worker_poll_seconds: float = 2.0
    worker_visibility_timeout_seconds: int = 300
    worker_max_attempts: int = 3
    worker_retry_delay_seconds: int = 30
    worker_heartbeat_stale_seconds: int = 60
    sse_poll_seconds: float = 1.0
    sse_max_seconds: int = 600

    @model_validator(mode="after")
    def _weights_sum_to_one(self) -> "Settings":
        total = (
            self.weight_must_have
            + self.weight_nice_to_have
            + self.weight_experience
            + self.weight_projects
            + self.weight_education
        )
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"scoring weights must sum to 1.0, got {total}")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
