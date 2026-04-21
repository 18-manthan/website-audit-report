from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore")

    redis_url: str = "redis://localhost:6379/0"
    rq_queue_name: str = "audit"
    google_psi_api_key: str | None = None
    verify_ssl: bool = True

    # Optional LLM (OpenAI-compatible)
    llm_enabled: bool = False
    llm_base_url: str | None = None
    llm_api_key: str | None = None
    llm_model: str = "gpt-4o-mini"

    # Provider-specific convenience (Groq)
    groq_api_key: str | None = None


settings = Settings()

